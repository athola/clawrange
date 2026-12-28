"""Stored homelab rows that are damaged: said out loud, never read as fine."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from homelab import findings, report, security_service, service, sources
from homelab.config import HomelabConfig
from homelab.models import (
    Census,
    Device,
    EntityState,
    Observation,
    WatchConfig,
    WatchState,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
CFG = HomelabConfig.from_block({"census": {"url": "http://192.0.2.7"}})
DEVICE = Device("00:00:5E:00:53:01", "192.0.2.10", "printer", "br", "", True)


def _census(ports=(22,), **kw):
    return Census(when=T0, devices=(DEVICE,), mgmt_ports=ports, **kw)


@pytest.fixture()
def watch(brain_db, monkeypatch):
    """Run one pass over ``census``; returns the messages it sent."""

    async def run(census=None):
        async def observe(cfg, now, **kw):
            return Observation(
                now=now, configured=frozenset({"census"}), census=census or _census()
            )

        sent = []

        async def notify(text):
            sent.append(text)
            return True

        monkeypatch.setattr(sources, "observe", observe)
        await service.run_watch(brain_db, CFG, now=T0, notify=notify)
        return sent

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize("junk", ["22,23", {"22": True}, [22, "23"], [True]])
async def test_a_damaged_port_baseline_is_not_relearned_in_silence(
    brain_db, watch, junk
):
    await watch()
    row = brain_db.homelab_get("watch")
    brain_db.homelab_put("watch", {**row, "baseline_ports": junk})
    sent = await watch(_census(ports=(22, 23)))
    assert len(sent) == 1 and service.STATE_UNREADABLE_ALERT in sent[0]
    assert await watch(_census(ports=(22, 23))) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("drop", [True, False])
async def test_a_row_with_no_port_baseline_yet_still_loads(brain_db, watch, drop):
    await watch(_census(ports=None))
    row = brain_db.homelab_get("watch")
    if drop:
        del row["baseline_ports"]
        brain_db.homelab_put("watch", row)
    assert await watch() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["[1]", '{"lines": "text"}', "not json"])
async def test_a_damaged_outbox_says_alerts_may_be_lost(brain_db, watch, stored):
    await watch()
    brain_db._conn.execute(
        "UPDATE homelab_state SET value = ? WHERE key = 'outbox'", (stored,)
    )
    sent = await watch()
    assert len(sent) == 1 and service.OUTBOX_UNREADABLE_ALERT in sent[0]
    assert await watch() == []


def _health(brain_db, source=None, **row):
    entry = {
        "ok": True,
        "last_success": T0.isoformat(),
        "failures": 0,
        **(source or {}),
    }
    record = {"sources": {"census": entry}, "last_run": T0.isoformat(), **row}
    brain_db.homelab_put("health", record)
    return service.health(brain_db, CFG, detail=False, now=T0)


def test_a_sound_health_row_is_ok(brain_db):
    assert _health(brain_db)["status"] == "ok"


@pytest.mark.parametrize("junk", ["three", [1], {"n": 1}, float("inf"), True])
def test_junk_failures_do_not_break_the_public_route(brain_db, junk):
    out = _health(brain_db, {"failures": junk})
    assert out["sources"]["census"]["failures"] == 0


@pytest.mark.parametrize("junk", [12345, [], {}, "yesterday"])
def test_a_junk_last_run_reads_as_stalled(brain_db, junk):
    assert "watch_stalled" in _health(brain_db, last_run=junk)["problems"]


@pytest.mark.parametrize(
    ("checks", "read"), [(True, 1), (-5, 1), (0, 1), ("4", 1), (4, 4)]
)
def test_offline_checks_are_a_positive_whole_number(checks, read):
    row = json.loads(json.dumps({"since": T0.isoformat(), "checks": checks}))
    off = service._parse_offline(row)
    assert off is not None and off.checks == read and type(off.checks) is int


def test_an_unparseable_unavailable_time_starts_over():
    """Read as "now" on every pass, the entity would never alert."""
    state = WatchState(
        learned={"ha": True}, ha_unavailable_since={"light.made_up": "junk"}
    )
    texts = []
    for minutes in (0, 31):
        obs = Observation(
            now=T0 + timedelta(minutes=minutes),
            configured=frozenset({"ha"}),
            ha=(EntityState("light.made_up", "unavailable", "Lamp"),),
        )
        state, alerts = findings.evaluate(state, obs, WatchConfig())
        texts.append([a.text for a in alerts])
    assert texts[0] == [] and "Lamp" in texts[1][0]


# ─── a port scan that was only partly readable ──────────────────────

PARTLY = {"ports": "1 malformed open entries skipped"}


@pytest.mark.asyncio
async def test_a_partly_read_port_scan_is_no_baseline(brain_db, watch):
    await watch(_census(ports=(22,), part_errors=PARTLY))
    assert service.load_state(brain_db).baseline_ports is None
    assert await watch(_census(ports=(22, 53))) == []
    assert service.load_state(brain_db).baseline_ports == [22, 53]


@pytest.mark.asyncio
async def test_a_partly_read_port_scan_still_reports_an_opened_port(watch):
    await watch()
    sent = await watch(_census(ports=(22, 23), part_errors=PARTLY))
    assert "opened 23" in sent[0]


@pytest.mark.asyncio
async def test_a_partly_read_port_scan_cannot_be_accepted(brain_db, monkeypatch):
    async def fetch(cfg, **kw):
        return _census(ports=(22,), part_errors=PARTLY)

    monkeypatch.setattr(sources, "fetch_census", fetch)
    with pytest.raises(ValueError, match="only partly"):
        await security_service.propose(brain_db, CFG, {"kind": "accept_ports"})


def test_a_stored_time_without_a_zone_does_not_break_the_net_report():
    state = WatchState(
        census_baseline_at=T0.isoformat(),
        known_macs={"00:00:5E:00:53:02": "2026-01-02T12:00:00"},
    )
    obs = Observation(now=T0, configured=frozenset({"census"}), census=_census())
    assert "New since baseline: 1" in report.render_net(obs, state)
