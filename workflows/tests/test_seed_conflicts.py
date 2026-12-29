"""Seeding meets rows the operator made: a clash skips one row, never boot."""

import logging

from fastapi.testclient import TestClient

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
