"""Requests the API must refuse or explain: numbers and text SQLite cannot
take, slugs that hide a page, links of another page, failed look-ups and a
failed seed at startup."""

import sqlite3
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import app as app_module
import github_search

HUGE = 10**20
HALF = "\\ud83d"  # half an emoji, as JSON text
JSON = {"content-type": "application/json"}


@pytest.fixture()
def page(client):
    def make(slug, **extra):
        body = {"slug": slug, "title": "T", "page_type": "note", **extra}
        return client.post("/brain/pages", json=body)

    return make


# ─── Numbers ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path", ["/brain/pages", "/brain/pages/a/timeline", "/research/sessions"]
)
@pytest.mark.parametrize(("limit", "status"), [(HUGE, 422), (0, 422), (1000, 200)])
def test_list_limits_are_bounded(client, page, path, limit, status):
    page("a")
    assert client.get(path, params={"limit": limit}).status_code == status


def test_a_link_id_past_64_bits_is_refused(client, page):
    page("a")
    assert client.delete(f"/brain/pages/a/links/{HUGE}").status_code == 422


# ─── Half a character ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/task", f'{{"description": "cut {HALF}"}}'),
        ("/task", f'{{"description": "ok", "priority": 9, "source": "{HALF}"}}'),
        ("/brain/pages", f'{{"slug":"a","title":"{HALF}","page_type":"note"}}'),
        ("/projects", f'{{"slug":"a","owner":"o","repo":"{HALF}"}}'),
        ("/webhook/test", f'{{"a": "{HALF}"}}'),
    ],
)
def test_half_an_emoji_is_a_422(client, brain_db, path, body):
    r = client.post(path, content=body, headers=JSON)
    assert r.status_code == 422
    assert "half a character" in r.json()["detail"]
    assert brain_db.list_tasks() == [] and brain_db.get_page("a") is None


def test_a_whole_emoji_is_stored(client):
    r = client.post("/task", content='{"description": "\\ud83d\\ude00"}', headers=JSON)
    assert r.json()["description"] == "\U0001f600"


def test_other_bad_input_still_says_what_is_wrong(client):
    r = client.post("/task", json={"description": "x", "priority": 9})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "priority"]


@pytest.mark.parametrize("body", [None, {"description": "fine"}])
def test_an_encoding_error_of_our_own_is_not_blamed_on_the_caller(
    app, brain_db, monkeypatch, body
):
    def broken(*_a, **_k):
        "\ud83d".encode()

    monkeypatch.setattr(brain_db, "list_tasks", broken)
    monkeypatch.setattr(brain_db, "create_task", broken)
    client = TestClient(app, raise_server_exceptions=False)
    r = client.post("/task", json=body) if body else client.get("/task")
    assert r.status_code == 500


# ─── Slugs ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "slug",
    ["", "  ", "guide/links", "a/b/tags", "/graph", "guide/tags/x", "guide/links/1"],
)
def test_a_slug_that_hides_the_page_is_refused(page, slug):
    assert page(slug).status_code == 422


@pytest.mark.parametrize("slug", ["links", "client/acme", "guide/linkset", "tags/x"])
def test_an_ordinary_slug_can_be_read_and_deleted(client, page, slug):
    assert page(slug).status_code == 200
    assert client.get(f"/brain/pages/{slug}").json()["slug"] == slug
    assert client.delete(f"/brain/pages/{slug}").status_code == 200


# ─── Links ────────────────────────────────────────────────────────


def test_a_link_is_deleted_only_through_its_own_pages(client, page):
    for slug in "abc":
        page(slug)
    links = "/brain/pages/a/links"
    for end in "ab":  # either end of the link will do
        link = client.post(links, json={"to_slug": "b"}).json()["id"]
        for other in ("c", "nonexistent"):
            r = client.delete(f"/brain/pages/{other}/links/{link}")
            assert r.status_code == 404
        assert client.get(links).json()["total"] == 1
        assert client.delete(f"/brain/pages/{end}/links/{link}").status_code == 200
        assert client.get(links).json()["total"] == 0


# ─── GitHub traffic ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("configured", "why"), [(False, "GITHUB_PAT"), (True, "API call failed")]
)
def test_failed_traffic_is_a_502_with_the_reason(
    client, brain_db, monkeypatch, configured, why
):
    brain_db.upsert_project("p", "o", "r")
    monkeypatch.setattr(github_search, "get_self_traffic", AsyncMock(return_value=None))
    monkeypatch.setattr(
        github_search, "is_configured", AsyncMock(return_value=configured)
    )
    r = client.post("/scan/github", json={"kind": "self_traffic", "project_slug": "p"})
    assert r.status_code == 502
    assert "o/r" in r.json()["detail"] and why in r.json()["detail"]


# ─── A failed seed at startup ─────────────────────────────────────


def test_the_app_starts_when_seeding_fails_and_says_so(app, monkeypatch):
    def broken(_db, _profile):
        raise sqlite3.IntegrityError("UNIQUE constraint failed: schedules.name")

    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(app_module, "notify", notify)
    monkeypatch.setattr(app_module, "seed_from_profile", broken)
    monkeypatch.setattr(app_module.auth, "is_authenticated", lambda _r: True)
    with TestClient(app) as client:
        body = client.get("/healthz").json()
        assert client.get("/sched").status_code == 200
    assert body["status"] == "degraded" and "profile" in body["problems"]
    assert "seeding failed" in body["profile"]["error"]
    assert body["profile"]["name"]  # the profile itself is in use
    assert "seeding failed" in notify.await_args.args[0]


# ─── The paid hint ────────────────────────────────────────────────


def test_the_paid_hint_works_in_telegram(client, monkeypatch):
    """OpenClaw swallows a message that starts with an exclamation mark."""
    monkeypatch.setattr(app_module, "notify", AsyncMock(return_value=True))
    monkeypatch.setattr(app_module.llm_proxy, "_check_openrouter_balance", AsyncMock())
    text = client.post("/tier/notify").json()["message"]
    assert "add !paid at the end of a message" in text
    assert "send !" not in text


# ─── Time windows ─────────────────────────────────────────────────


@pytest.mark.parametrize("since", ["1w", "unknown", "", "0d", "7d; drop", "7d\n"])
@pytest.mark.parametrize("path", ["/scan/reddit", "/research"])
def test_a_time_window_nobody_can_read_is_a_422(client, path, since):
    body = {"topic": "agents", "since": since}
    assert client.post(path, json=body).status_code == 422
