"""Tests for the CRM HTTP API router (FR-7).

The router is a factory mounted only when the active profile defines a CRM.
Tests build a throwaway FastAPI app around it with a temp SQLite CRM, a stub
LLM (for the NL query path), and an injected httpx client (for /crm/sync) so
everything runs offline.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from connectors import run_connector
from connectors.base import ConnectorBusy
from crm.sqlite_adapter import SQLiteCRM
from crm_api import create_crm_router
from generators.crm_jobs import pipeline_generator
from tests.helpers import LEADS_CSV, crm_profile, lead_spec


@pytest.fixture()
def client(tmp_path):
    crm = SQLiteCRM(str(tmp_path / "crm.db"))
    crm.init()
    crm.upsert(
        "leads",
        [
            {"name": "A", "email": "a@x.com", "status": "new"},
            {"name": "B", "email": "b@x.com", "status": "won"},
        ],
        "email",
    )

    async def stub_llm(prompt):
        return '{"template": "new_leads_count", "params": {"window": "7d"}}'

    http = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=LEADS_CSV))
    )

    app = FastAPI()
    app.include_router(
        create_crm_router(crm_profile(), crm, llm=stub_llm, http_client=http)
    )
    return TestClient(app)


def test_templates_endpoint(client):
    r = client.get("/crm/templates")
    assert r.status_code == 200
    names = {t["name"] for t in r.json()["templates"]}
    assert names == {"new_leads_count", "leads_by_status"}


def test_leads_endpoint_filter(client):
    r = client.get("/crm/leads", params={"status": "won"})
    assert r.status_code == 200
    rows = r.json()["rows"]
    assert [row["email"] for row in rows] == ["b@x.com"]


def test_query_run_endpoint(client):
    r = client.post(
        "/crm/query/run", json={"template": "leads_by_status", "params": {}}
    )
    assert r.status_code == 200
    rows = r.json()["rows"]
    assert {row["status"] for row in rows} == {"new", "won"}


def test_query_nl_endpoint(client):
    r = client.post("/crm/query", json={"prompt": "how many leads this week?"})
    assert r.status_code == 200
    body = r.json()
    assert body["template"] == "new_leads_count"
    assert "2" in body["answer"]


def test_sync_endpoint(client):
    r = client.post("/crm/sync/portal-leads")
    assert r.status_code == 200
    assert r.json()["written"] == 2


def test_healthz_crm(client):
    r = client.get("/healthz/crm")
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is True
    assert body["adapter"]["status"] == "ok"
    assert "portal-leads" in body["connectors"]


def test_shipped_lead_lookup_matches_phone(tmp_path):
    """The n8n lead-status webhook matched by name or phone; its replacement,
    the lead-crm profile's lead_lookup template, must too."""
    import tenant_profile

    crm = SQLiteCRM(str(tmp_path / "crm.db"))
    crm.init()
    crm.upsert(
        "leads",
        [
            {
                "name": "Ada",
                "email": "ada@x.com",
                "phone": "512-555-0101",
                "status": "new",
            }
        ],
        "email",
    )
    profile = tenant_profile.load_profile("lead-crm", env={})

    async def no_llm(prompt):
        return "{}"

    app = FastAPI()
    app.include_router(create_crm_router(profile, crm, llm=no_llm))
    r = TestClient(app).post(
        "/crm/query/run",
        json={"template": "lead_lookup", "params": {"q": "555-0101"}},
    )
    assert r.status_code == 200
    assert [row["name"] for row in r.json()["rows"]] == ["Ada"]


@pytest.mark.parametrize(
    ("failure", "logged"),
    [
        (lambda r: httpx.Response(403), "HTTP 403"),
        (httpx.ConnectError("refused https://p/e?token=SECRET"), "connection failed"),
        # What a token with a stray newline gets from h11.
        (httpx.LocalProtocolError("Illegal header value b'SECRET'"), "request failed"),
        (RuntimeError("odd reply from https://p/e?token=SECRET"), "odd reply"),
    ],
)
def test_sync_failure_is_logged_without_the_url(tmp_path, caplog, failure, logged):
    crm = SQLiteCRM(str(tmp_path / "crm.db"))
    crm.init()

    def portal(request):
        if isinstance(failure, Exception):
            raise failure
        return failure(request)

    spec = {**lead_spec(), "source": {"kind": "http_csv", "url": "https://p/?k=SECRET"}}
    profile = crm_profile()
    profile.raw["connectors"] = [spec]
    http = httpx.Client(transport=httpx.MockTransport(portal))
    app = FastAPI()
    app.include_router(create_crm_router(profile, crm, http_client=http))
    assert TestClient(app).post("/crm/sync/portal-leads").status_code == 502
    brain = SimpleNamespace(status=[])
    brain.update_schedule_status = lambda *row: brain.status.append(row)
    asyncio.run(
        pipeline_generator(
            brain, "portal-leads", profile, crm, schedule_id="s", http_client=http
        )
    )
    assert caplog.text.count(logged) == 2 and logged in brain.status[0][2]
    for text in (caplog.text, brain.status[0][2]):
        assert "SECRET" not in text and "://" not in text


def test_sync_failure_hides_upstream_detail(tmp_path):
    """httpx error text includes the full URL, which can carry a token."""
    crm = SQLiteCRM(str(tmp_path / "crm.db"))
    crm.init()

    def boom(req):
        raise httpx.ConnectError("failed to reach https://p/e?token=SECRET")

    http = httpx.Client(transport=httpx.MockTransport(boom))
    app = FastAPI()
    app.include_router(create_crm_router(crm_profile(), crm, http_client=http))
    r = TestClient(app).post("/crm/sync/portal-leads")
    assert r.status_code == 502
    assert "SECRET" not in r.text


def test_a_connector_syncs_once_at_a_time(tmp_path):
    """GIVEN a sync that is still fetching, as the hourly job runs it
    WHEN the API or a second job starts the same connector
    THEN it is refused, another connector runs, and the lock is released."""
    crm = SQLiteCRM(str(tmp_path / "crm.db"))
    crm.init()
    fetching, release = threading.Event(), threading.Event()

    def slow(request):
        fetching.set()
        assert release.wait(10)
        return httpx.Response(200, text=LEADS_CSV)

    def client(handler):
        return httpx.Client(transport=httpx.MockTransport(handler))

    fast = client(lambda r: httpx.Response(200, text=LEADS_CSV))
    app = FastAPI()
    app.include_router(create_crm_router(crm_profile(), crm, http_client=fast))
    api = TestClient(app)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(run_connector, lead_spec(), crm, http_client=client(slow))
        try:
            assert fetching.wait(10)
            assert api.post("/crm/sync/portal-leads").status_code == 409
            with pytest.raises(ConnectorBusy, match="already syncing"):
                run_connector(lead_spec(), crm, http_client=fast)
            other = {**lead_spec(), "id": "other"}
            assert run_connector(other, crm, http_client=fast)["written"] == 2
        finally:
            release.set()
        counts = job.result(10)
        assert (counts["kept"], counts["written"]) == (2, 0)  # "other" stored them
    assert api.post("/crm/sync/portal-leads").status_code == 200


def test_a_failed_sync_does_not_keep_the_connector_busy(tmp_path):
    crm = SQLiteCRM(str(tmp_path / "crm.db"))
    crm.init()
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            run_connector(lead_spec(), crm, http_client=http)
