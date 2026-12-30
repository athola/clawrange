"""Seeding meets rows the operator made: a clash skips one row, never boot."""

import asyncio
import json
import logging

import pytest
from fastapi.testclient import TestClient

import chat_commands
from app import create_app
from generators import seeding
from tenant_profile import Profile


def _profile() -> Profile:
    def project(slug: str) -> dict:
        return {"slug": slug, "owner": "acme", "repo": slug}

    def schedule(sid: str) -> dict:
        return {
            "id": sid,
            "name": f"The {sid}",
            "kind": "custom_scan",
            "cron": "0 8 * * *",
            "kwargs": {"topic": "x"},
        }

    return Profile(
        name="t",
        raw={
            "profile": "t",
            "seeds": {
                "projects": [project("one"), project("two"), project("three")],
                "schedules": [schedule("a"), schedule("b"), schedule("c")],
            },
        },
    )


def test_a_reused_schedule_name_skips_only_that_schedule(brain_db, caplog):
    brain_db.upsert_schedule("mine", "The b", "custom_scan", "0 9 * * *", {})
    with caplog.at_level(logging.WARNING, logger="clawrange.generators"):
        seeding.seed_from_profile(brain_db, _profile())
    assert {s["id"] for s in brain_db.list_schedules()} == {"mine", "a", "c"}
    assert brain_db.get_schedule("mine")["cron"] == "0 9 * * *"
    assert "schedule b " in caplog.text


def test_a_tracked_repo_under_another_slug_skips_only_that_project(brain_db, caplog):
    brain_db.upsert_project("mine", "acme", "two")
    with caplog.at_level(logging.WARNING, logger="clawrange.generators"):
        rows = seeding.seed_from_profile(brain_db, _profile())
    assert {p["slug"] for p in brain_db.list_projects()} == {"mine", "one", "three"}
    assert [r["slug"] for r in rows] == ["one", "three"]
    assert len(brain_db.list_schedules()) == 3
    assert "project two " in caplog.text


def test_the_service_boots_with_both_clashes(brain_db, monkeypatch, tmp_path):
    brain_db.upsert_schedule("mine", "The b", "custom_scan", "0 9 * * *", {})
    brain_db.upsert_project("mine", "acme", "two")
    monkeypatch.setattr("app.load_profile", lambda *a, **k: _profile())
    monkeypatch.setenv("SOUL_PATH", str(tmp_path / "soul.md"))
    with TestClient(create_app(brain_db)) as client:
        assert client.get("/healthz").status_code == 200
    assert brain_db.get_schedule("c") is not None


# ─── What the owner deleted stays deleted ─────────────────────────


def _chat(handler, db, *args, **kwargs):
    return asyncio.run(handler(*args, brain_db=db, **kwargs))


def _ids(db):
    return (
        {s["id"] for s in db.list_schedules()},
        {p["slug"] for p in db.list_projects()},
    )


@pytest.mark.parametrize("by", ["api", "chat"])
def test_a_deleted_seed_does_not_come_back_at_the_next_start(brain_db, client, by):
    seeding.seed_from_profile(brain_db, _profile())
    if by == "api":
        assert client.delete("/sched/b").status_code == 200
        assert client.delete("/projects/two").status_code == 200
    else:
        sched = chat_commands._handle_sched_command
        assert "Removed" in _chat(sched, brain_db, "rm", "The b", scheduler=None)
        projects = chat_commands._handle_projects_command
        assert "Removed" in _chat(projects, brain_db, "rm", "two")
    for _ in range(2):
        seeding.seed_from_profile(brain_db, _profile())
        assert _ids(brain_db) == ({"a", "c"}, {"one", "three"})


def test_adding_a_deleted_seed_again_forgets_the_deletion(brain_db, client):
    """Otherwise a database that lost the row later would never seed it."""
    seeding.seed_from_profile(brain_db, _profile())
    client.delete("/sched/b")
    client.delete("/projects/two")
    body = {"id": "b", "name": "The b", "kind": "custom_scan", "cron": "0 7 * * *"}
    assert client.post("/sched", json=body).status_code == 200
    repo = {"slug": "two", "owner": "acme", "repo": "two"}
    assert client.post("/projects", json=repo).status_code == 200
    seeding.seed_from_profile(brain_db, _profile())
    assert brain_db.get_schedule("b")["cron"] == "0 7 * * *"
    assert not brain_db.was_removed("schedule", "b")
    assert not brain_db.was_removed("project", "two")


def test_a_row_missing_without_a_deletion_is_seeded(brain_db):
    """A database from before deletions were remembered starts as it did."""
    seeding.seed_from_profile(brain_db, _profile())
    brain_db._conn.execute("DELETE FROM schedules WHERE id = 'b'")
    brain_db._conn.execute("DELETE FROM projects WHERE slug = 'two'")
    brain_db._conn.commit()
    assert not brain_db.delete_schedule("b")  # nothing there to remember
    seeding.seed_from_profile(brain_db, _profile())
    assert _ids(brain_db) == ({"a", "b", "c"}, {"one", "two", "three"})


# ─── A copied profile on the same brain ───────────────────────────


def _reflecting(name: str) -> Profile:
    schedule = {
        "id": "reflect",
        "name": "Reflect",
        "kind": "persona_reflect",
        "cron": "0 8 * * *",
    }
    return Profile(name=name, raw={"seeds": {"schedules": [schedule]}})


def test_a_stored_reflection_follows_the_active_profile(brain_db):
    """Older versions stored the profile's name on the row, and proposals
    filed under a former profile can never be approved."""
    brain_db.upsert_schedule(
        "reflect",
        "Reflect",
        "persona_reflect",
        "0 6 * * *",
        {"profile_name": "original", "note": "kept"},
    )
    brain_db.set_schedule_paused("reflect", True)
    seeding.seed_from_profile(brain_db, _reflecting("copy"))
    row = brain_db.get_schedule("reflect")
    assert json.loads(row["kwargs"]) == {"note": "kept"}
    assert (row["cron"], row["paused"]) == ("0 6 * * *", 1)
