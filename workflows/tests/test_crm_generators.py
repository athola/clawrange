"""Tests for the CRM-facing generators (FR-6).

``pipeline_generator`` runs a profile connector into the CRM and reports;
``crm_digest_generator`` formats query templates into a Telegram digest.
Both take injectable ``profile``/``crm`` so tests stay offline, and
``telegram.notify`` is monkeypatched to capture delivery.
"""

from __future__ import annotations

import httpx
import pytest

import telegram
from connectors.base import ConnectorBusy
from crm.sqlite_adapter import SQLiteCRM
from generators import GENERATORS, crm_jobs
from scheduler import status_kind
from tests.helpers import LEADS_CSV, crm_profile


class FakeBrain:
    """Minimal brain_db stand-in capturing schedule-status writes."""

    def __init__(self):
        self.status: list[tuple[str, str]] = []

    def update_schedule_status(self, schedule_id, last_run, last_status):
        self.status.append((schedule_id, last_status))


@pytest.fixture()
def crm(tmp_path):
    c = SQLiteCRM(str(tmp_path / "crm.db"))
    c.init()
    return c


def test_crm_generators_registered():
    assert "pipeline" in GENERATORS
    assert "crm_digest" in GENERATORS


@pytest.mark.asyncio
async def test_pipeline_generator_writes_and_reports(crm, monkeypatch):
    sent = []

    async def fake_notify(msg):
        sent.append(msg)
        return True

    monkeypatch.setattr(telegram, "notify", fake_notify)
    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=LEADS_CSV))
    )
    fb = FakeBrain()

    counts = await crm_jobs.pipeline_generator(
        fb,
        connector="portal-leads",
        profile=crm_profile(),
        crm=crm,
        schedule_id="lead-sync",
        http_client=client,
    )

    assert counts["written"] == 2
    assert len(crm.list("leads")) == 2
    assert fb.status and fb.status[-1][0] == "lead-sync"
    assert "2 written" in fb.status[-1][1]
    assert sent  # delivered a one-line summary


@pytest.mark.asyncio
async def test_pipeline_messages_only_when_a_lead_is_new_or_changed(crm, monkeypatch):
    sent = []

    async def fake_notify(msg):
        sent.append(msg)
        return True

    monkeypatch.setattr(telegram, "notify", fake_notify)
    fb = FakeBrain()

    async def sync(text):
        client = httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, text=text))
        )
        return await crm_jobs.pipeline_generator(
            fb, "portal-leads", crm_profile(), crm, "lead-sync", http_client=client
        )

    await sync(LEADS_CSV)
    assert "2 new, 0 changed (2 fetched, 2 kept)" in sent.pop()
    await sync(LEADS_CSV)
    assert sent == []
    assert fb.status[-1][1] == "ok (0 written)"


@pytest.mark.asyncio
@pytest.mark.parametrize(("new", "messages"), [(0, 0), (2, 1)])
async def test_rejected_leads_show_in_the_status(monkeypatch, new, messages):
    """A lead the CRM never takes is an error to fix, not an hourly message."""
    sent = []

    async def fake_notify(msg):
        sent.append(msg)
        return True

    monkeypatch.setattr(telegram, "notify", fake_notify)
    counts = {"fetched": 9, "kept": 9, "written": new, "new": new}
    counts |= {"changed": 0, "rejected": 1}
    monkeypatch.setattr(crm_jobs, "run_connector", lambda *a, **k: counts)
    fb = FakeBrain()
    await crm_jobs.pipeline_generator(
        fb, "portal-leads", crm_profile(), object(), "lead-sync"
    )
    assert len(sent) == messages and all("1 rejected" in m for m in sent)
    assert fb.status[-1][1] == f"error ({new} written, 1 rejected)"
    assert status_kind(fb.status[-1][1]) == "error"


@pytest.mark.asyncio
async def test_pipeline_generator_unknown_connector(crm, monkeypatch):
    async def fake_notify(msg):
        return True

    monkeypatch.setattr(telegram, "notify", fake_notify)
    fb = FakeBrain()
    counts = await crm_jobs.pipeline_generator(
        fb,
        connector="does-not-exist",
        profile=crm_profile(),
        crm=crm,
        schedule_id="lead-sync",
    )
    assert counts is None  # graceful: no crash, no rows


@pytest.mark.asyncio
async def test_crm_digest_generator_formats_and_delivers(crm, monkeypatch):
    crm.upsert(
        "leads",
        [
            {"name": "A", "email": "a@x.com", "status": "new"},
            {"name": "B", "email": "b@x.com", "status": "won"},
        ],
        "email",
    )
    sent = []

    async def fake_notify(msg):
        sent.append(msg)
        return True

    monkeypatch.setattr(telegram, "notify", fake_notify)
    fb = FakeBrain()

    digest = await crm_jobs.crm_digest_generator(
        fb,
        queries=["new_leads_count", "leads_by_status"],
        profile=crm_profile(),
        crm=crm,
        schedule_id="crm-digest",
    )

    assert sent and sent[0] == digest
    assert "new\\_leads\\_count" in digest  # escaped for Telegram Markdown
    assert "won" in digest  # leads_by_status row rendered


@pytest.mark.asyncio
async def test_pipeline_runs_connector_off_the_event_loop(crm, monkeypatch):
    import threading

    seen = {}
    real = crm_jobs.run_connector

    def spy(spec, adapter, http_client=None):
        seen["thread"] = threading.current_thread()
        return real(spec, adapter, http_client=http_client)

    monkeypatch.setattr(crm_jobs, "run_connector", spy)

    async def ok(msg):
        return True

    monkeypatch.setattr(telegram, "notify", ok)
    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=LEADS_CSV))
    )
    await crm_jobs.pipeline_generator(
        FakeBrain(),
        connector="portal-leads",
        profile=crm_profile(),
        crm=crm,
        http_client=client,
    )
    assert seen["thread"] is not threading.main_thread()


@pytest.mark.asyncio
async def test_pipeline_status_records_failed_delivery(crm, monkeypatch):
    async def down(msg):
        return False

    async def no_sleep(_):
        return None

    monkeypatch.setattr(telegram, "notify", down)
    monkeypatch.setattr("asyncio.sleep", no_sleep)
    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=LEADS_CSV))
    )
    fb = FakeBrain()
    await crm_jobs.pipeline_generator(
        fb,
        connector="portal-leads",
        profile=crm_profile(),
        crm=crm,
        schedule_id="lead-sync",
        http_client=client,
    )
    assert "telegram FAILED 0/1" in fb.status[-1][1]


@pytest.mark.asyncio
async def test_crm_digest_splits_and_records_delivery(crm, monkeypatch):
    sent = []

    async def fake_notify(msg):
        sent.append(msg)
        return len(sent) == 1  # first chunk lands, the rest fail

    async def no_sleep(_):
        return None

    monkeypatch.setattr(telegram, "notify", fake_notify)
    monkeypatch.setattr("asyncio.sleep", no_sleep)
    monkeypatch.setattr(
        "crm.query._format_rows", lambda t, r: "row " * 1500, raising=True
    )
    fb = FakeBrain()
    await crm_jobs.crm_digest_generator(
        fb,
        queries=["new_leads_count"],
        profile=crm_profile(),
        crm=crm,
        schedule_id="crm-digest",
    )
    assert all(len(m) <= 4096 for m in sent)
    assert fb.status[-1][1].startswith("FAILED telegram 1/")


@pytest.mark.asyncio
async def test_pipeline_met_by_a_running_sync_is_skipped_not_failed(crm, monkeypatch):
    """The other run does the work, so the dashboard must not show an error."""

    def busy(*args, **kwargs):
        raise ConnectorBusy("connector 'leads' is already syncing")

    monkeypatch.setattr(crm_jobs, "run_connector", busy)
    fb = FakeBrain()
    profile = crm_profile()
    await crm_jobs.pipeline_generator(
        fb,
        connector=profile.connectors[0]["id"],
        profile=profile,
        crm=crm,
        schedule_id="lead-sync",
    )
    status = fb.status[-1][1]
    assert status == "skipped (connector 'leads' is already syncing)"
    assert status_kind(status) == "ok"
