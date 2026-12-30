"""Request checks on /sched, /task, /projects, /scan and /research, and the
startup notice for a broken persona."""

import asyncio
import json

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

import app as app_module

# ─── Resume ───────────────────────────────────────────────────────


@pytest.fixture()
def live(app):
    """The app with a scheduler that holds jobs but never starts."""
    app.state.scheduler = AsyncIOScheduler(timezone="UTC")
    return app.state.scheduler


def test_resume_that_cannot_register_says_so_and_stays_paused(client, brain_db, live):
    brain_db.upsert_schedule("s", "S", "gone_kind", "0 9 * * *")
    brain_db.set_schedule_paused("s", True)
    r = client.patch("/sched/s", json={"paused": False})
    assert r.status_code == 409
    assert "still paused" in r.json()["detail"]
    assert brain_db.get_schedule("s")["paused"] == 1


# ─── /sched by name ───────────────────────────────────────────────


def test_patch_by_name_changes_the_schedule_it_found(client, brain_db, live):
    brain_db.upsert_schedule("id1", "morning", "custom_scan", "0 9 * * *")
    r = client.patch("/sched/morning", json={"cron": "0 8 * * *"})
    assert (r.status_code, r.json()["id"]) == (200, "id1")
    r = client.patch("/sched/morning", json={"paused": True})
    assert (r.status_code, r.json()["paused"]) == (200, 1)
    assert brain_db.get_schedule("id1")["paused"] == 1
    r = client.patch("/sched/morning", json={"paused": False})
    assert (r.status_code, r.json()["paused"]) == (200, 0)
    assert live.get_job("marketing_id1") is not None
    assert [s["id"] for s in brain_db.list_schedules()] == ["id1"]


def test_delete_by_name_removes_row_and_job(client, brain_db, live):
    client.post(
        "/sched",
        json={"id": "id1", "name": "m", "kind": "custom_scan", "cron": "0 9 * * *"},
    )
    assert live.get_job("marketing_id1") is not None
    assert client.delete("/sched/m").status_code == 200
    assert brain_db.list_schedules() == []
    assert live.get_job("marketing_id1") is None
    assert client.delete("/sched/m").status_code == 404


def test_misspelled_patch_field_is_refused(client, brain_db):
    brain_db.upsert_schedule("s", "S", "custom_scan", "0 9 * * *")
    r = client.patch("/sched/s", json={"pasued": True})
    assert r.status_code == 422
    assert "pasued" in json.dumps(r.json())


# ─── Duplicates ───────────────────────────────────────────────────


def test_duplicate_schedule_name_is_409(client, brain_db):
    body = {"id": "a", "name": "m", "kind": "custom_scan", "cron": "0 9 * * *"}
    assert client.post("/sched", json=body).status_code == 200
    r = client.post("/sched", json={**body, "id": "b"})
    assert r.status_code == 409
    assert "'m'" in r.json()["detail"]
    assert [s["id"] for s in brain_db.list_schedules()] == ["a"]


def test_duplicate_project_repo_is_409(client):
    body = {"slug": "a", "owner": "o", "repo": "r"}
    assert client.post("/projects", json=body).status_code == 200
    r = client.post("/projects", json={**body, "slug": "b"})
    assert r.status_code == 409
    assert "o/r" in r.json()["detail"]


# ─── Request checks ───────────────────────────────────────────────


@pytest.mark.parametrize("priority", [0, 6, 99, -1])
def test_priority_out_of_range_is_refused(client, priority):
    r = client.post("/task", json={"description": "x", "priority": priority})
    assert r.status_code == 422


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/scan/reddit", {"topic": ["a"]}),
        ("/scan/reddit", {"topic": "a", "limit": -1}),
        ("/scan/github", {"topic": ["a"]}),
        ("/scan/github", {"topic": "a", "limit": 0}),
        ("/scan/web", {"prompt": {"a": 1}}),
        ("/research", {"topic": "a", "limit": -1}),
        ("/research", {"topic": "a", "limit": 0}),
    ],
)
def test_malformed_scan_bodies_are_refused(client, path, body):
    assert client.post(path, json=body).status_code == 422


def test_scan_accepts_explicit_nulls(client, monkeypatch):
    """A body with nulls for the optional fields worked before typing."""

    async def none_found(*a, **k):
        return []

    monkeypatch.setattr(app_module.reddit_search, "search_subreddits", none_found)
    monkeypatch.setattr(app_module.github_search, "search_repos", none_found)
    r = client.post(
        "/scan/reddit", json={"topic": "a", "subreddits": None, "project_slug": None}
    )
    assert r.status_code == 200
    r = client.post("/scan/github", json={"topic": "a", "language": None})
    assert r.status_code == 200


# ─── Startup persona render ───────────────────────────────────────


def test_failed_startup_render_is_reported(app, brain_db, tmp_path, monkeypatch):
    from tenant_profile import Profile

    sent = []

    async def notify(text, *a, **k):
        sent.append(text)
        return True

    def broken(*a, **k):
        raise ValueError("bad template")

    monkeypatch.setattr(app_module, "load_profile", lambda: Profile(name="t", raw={}))
    monkeypatch.setattr(app_module, "render_all", broken)
    monkeypatch.setattr(app_module, "notify", notify)
    monkeypatch.setattr(app_module, "init_scheduler", lambda db: None)
    monkeypatch.setenv("SOUL_PATH", str(tmp_path / "missing" / "soul.md"))

    async def boot():
        async with app_module.lifespan(app):
            pass

    asyncio.run(boot())
    assert len(sent) == 1
    assert "persona" in sent[0] and "bad template" in sent[0]


def test_unwritable_soul_path_is_not_announced(app, brain_db, monkeypatch):
    """In the read-only container the default path fails on every boot."""
    from tenant_profile import Profile

    monkeypatch.setattr(app_module, "render_all", lambda *a: {"soul": False})
    app_module.init_profile(
        app, brain_db, profile=Profile(name="t", raw={}), soul_path="/nope/soul.md"
    )
    assert app.state.persona_error is None


def test_chat_resume_reports_the_failure(client, brain_db, live, monkeypatch):
    monkeypatch.setattr("llm_proxy.PROXY_AUTH_TOKEN", "test-token")
    brain_db.upsert_schedule("s", "S", "gone_kind", "0 9 * * *")
    brain_db.set_schedule_paused("s", True)
    r = client.post(
        "/commands/run",
        json={"text": "/sched resume s"},
        headers={"Authorization": "Bearer test-token"},
    )
    assert "still paused" in r.json()["reply"]
