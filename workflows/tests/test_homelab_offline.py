"""Offline detection (TR-033): with no internet on this machine, a Home
Assistant or Kuma that cannot be reached is not reported as down."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

import connectivity
import telegram
from homelab import service, sources
from homelab.config import HomelabConfig
from homelab.models import EntityState, Observation

# conftest swaps the probe out per test; this is the real one.
REAL_ONLINE = connectivity.online
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
CFG = HomelabConfig.from_block(
    {"home_assistant": {"url": "http://192.0.2.5:8123", "token": "t"}}
)


class Rig:
    """A watch whose HA and internet the test switches on and off."""

    def __init__(self, db, monkeypatch):
        self.db, self.now = db, T0
        self.online, self.error = True, ""
        self.sent: list[str] = []
        self.probes = 0

        async def observe(cfg, now, **kw):
            ha = None if self.error else (EntityState("light.a", "on", "A"),)
            return Observation(
                now=now,
                configured=frozenset({"ha"}),
                ha=ha,
                errors={"ha": self.error} if self.error else {},
            )

        async def online():
            self.probes += 1
            return self.online

        monkeypatch.setattr(sources, "observe", observe)
        monkeypatch.setattr(connectivity, "online", online)
        monkeypatch.setattr(
            "tenant_profile.operator_timezone", lambda *a, **k: "America/Chicago"
        )

    async def notify(self, text):
        self.sent.append(text)
        return self.online

    def passes(self, n, *, online=True, error=""):
        self.online, self.error = online, error
        for _ in range(n):
            out = asyncio.run(
                service.run_watch(self.db, CFG, now=self.now, notify=self.notify)
            )
            self.now += timedelta(minutes=5)
        return out


@pytest.fixture()
def rig(brain_db, monkeypatch):
    r = Rig(brain_db, monkeypatch)
    r.passes(1)
    return r


def test_offline_machine_does_not_blame_home_assistant(rig):
    out = rig.passes(6, online=False, error="connection failed")
    assert rig.sent == [] and out["offline"] is True
    rig.passes(1)
    assert len(rig.sent) == 1
    text = rig.sent[0]
    assert "offline from about Thu Jan 1, 6:05 AM to 6:35 AM" in text
    assert "unreachable" not in text and "is back" not in text
    assert "Home Assistant checks" in text and "Kuma" not in text
    rig.passes(2)
    assert len(rig.sent) == 1


def test_a_short_blip_says_nothing(rig):
    rig.passes(2, online=False, error="timed out")
    rig.passes(2)
    assert rig.sent == []


def test_a_real_outage_still_alerts(rig):
    out = rig.passes(3, error="connection failed")
    assert out["offline"] is False
    assert "Home Assistant is unreachable" in rig.sent[0]


def test_an_outage_that_outlasts_offline_alerts_afterwards(rig):
    rig.passes(4, online=False, error="connection failed")
    rig.passes(2, error="connection failed")
    assert not any("unreachable" in t for t in rig.sent)
    rig.passes(1, error="connection failed")
    assert "Home Assistant is unreachable" in rig.sent[-1]


@pytest.mark.parametrize(
    "error", ["HTTP 401", "TLS verification failed", "unexpected response shape"]
)
def test_a_source_that_answered_is_never_excused(rig, error):
    rig.passes(3, online=False, error=error)
    assert rig.sent and "Home Assistant" in rig.sent[0]


def test_no_probe_while_everything_answers(rig):
    rig.passes(3)
    assert rig.probes == 0


def test_the_notice_waits_for_quiet_mode_to_end(rig):
    rig.passes(4, online=False, error="connection failed")
    asyncio.run(service.quiet(rig.db, 10, rig.now))
    rig.passes(1)
    assert rig.sent == []
    rig.now += timedelta(minutes=30)
    rig.passes(1)
    assert "to 6:25 AM" in rig.sent[0]


def test_two_stretches_in_quiet_mode_stay_two(rig):
    """Joined, the notice would claim the hours online in between."""
    rig.passes(4, online=False, error="connection failed")
    asyncio.run(service.quiet(rig.db, 120, rig.now))
    rig.passes(6)
    rig.passes(3, online=False, error="connection failed")
    rig.passes(1)
    assert rig.sent == []
    rig.now += timedelta(hours=2)
    rig.passes(1)
    assert "6:05 AM to 6:25 AM" in rig.sent[0]
    assert "6:55 AM to 7:10 AM" in rig.sent[0]
    rig.passes(2)
    assert len(rig.sent) == 1


def test_a_blip_after_a_finished_stretch_does_not_extend_it(rig):
    rig.passes(4, online=False, error="connection failed")
    asyncio.run(service.quiet(rig.db, 120, rig.now))
    rig.passes(6)
    rig.passes(1, online=False, error="connection failed")
    rig.passes(1)
    rig.now += timedelta(hours=2)
    rig.passes(1)
    assert rig.sent[0].count("was offline") == 1
    assert "6:05 AM to 6:25 AM" in rig.sent[0]


def test_a_finished_stretch_stored_by_the_older_version_is_announced(rig):
    rig.db.homelab_put(
        service.OFFLINE_KEY,
        {
            "since": T0.isoformat(),
            "checks": 4,
            "ended": (T0 + timedelta(minutes=20)).isoformat(),
        },
    )
    rig.passes(1)
    assert "6:00 AM to 6:20 AM" in rig.sent[0]
    rig.passes(1)
    assert len(rig.sent) == 1


def test_exactly_the_threshold_is_announced(rig):
    rig.passes(3, online=False, error="connection failed")
    rig.passes(1)
    assert len(rig.sent) == 1 and "offline from" in rig.sent[0]


def test_a_long_stretch_ends_with_its_date(rig):
    rig.passes(3, online=False, error="connection failed")
    rig.now += timedelta(hours=20)
    rig.passes(1)
    assert "to Fri Jan 2, " in rig.sent[0]


def test_sources_that_answer_do_not_end_an_offline_stretch(rig):
    """The LAN can work while the internet is still down."""
    rig.passes(3, online=False, error="connection failed")
    out = rig.passes(3, online=False)
    assert out["offline"] is True and rig.sent == []
    rig.passes(1)
    assert "6:05 AM to 6:35 AM" in rig.sent[0]


def test_an_undelivered_notice_is_retried(rig):
    rig.passes(4, online=False, error="connection failed")

    async def refuse(text):
        return False

    rig.error, rig.online = "", True
    asyncio.run(service.run_watch(rig.db, CFG, now=rig.now, notify=refuse))
    rig.passes(1)
    assert "offline from" in rig.sent[0]


def test_health_names_the_machine(rig):
    rig.passes(1, online=False, error="connection failed")
    assert (
        "offline" in service.health(rig.db, CFG, detail=False, now=rig.now)["problems"]
    )
    rig.passes(1)
    assert service.health(rig.db, CFG, detail=False, now=rig.now)["status"] == "ok"


def test_health_is_not_offline_once_the_stretch_ended_in_quiet_mode(rig):
    rig.passes(4, online=False, error="connection failed")
    asyncio.run(service.quiet(rig.db, 60, rig.now))
    rig.passes(1)
    health = service.health(rig.db, CFG, detail=False, now=rig.now)
    assert "offline" not in health["problems"]


def test_schedule_status_says_offline(rig, monkeypatch):
    from generators import common, homelab_jobs

    monkeypatch.setattr(homelab_jobs, "_homelab_config", lambda p: CFG)
    monkeypatch.setattr(telegram, "notify", rig.notify)
    seen = []
    monkeypatch.setattr(common, "_record_status", lambda db, sid, s: seen.append(s))
    rig.online, rig.error = False, "connection failed"
    asyncio.run(homelab_jobs.homelab_watch_generator(rig.db))
    assert "this machine is offline" in seen[0]


# ─── the probe ──────────────────────────────────────────────────────


def test_probe_is_online_when_any_host_connects(monkeypatch):
    closed = []

    class Writer:
        def close(self):
            closed.append(True)

    async def connect(host, port):
        if host == connectivity.PROBE_HOSTS[0][0]:
            raise OSError("no route")
        return None, Writer()

    monkeypatch.setattr(connectivity.asyncio, "open_connection", connect)
    assert asyncio.run(REAL_ONLINE()) is True
    assert closed == [True]


def test_probe_is_offline_when_all_fail_or_hang(monkeypatch):
    async def connect(host, port):
        if host == connectivity.PROBE_HOSTS[0][0]:
            raise OSError("no route")
        await asyncio.sleep(30)

    monkeypatch.setattr(connectivity.asyncio, "open_connection", connect)
    assert asyncio.run(REAL_ONLINE(timeout=0.05)) is False
