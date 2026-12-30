"""Homelab service: watch runs, outbox, health, actions. Synthetic data only."""

import json
from datetime import UTC, datetime, timedelta

import pytest

import alert_catchup
import telegram
from errors import UpstreamError
from homelab import actions, findings, service, sources
from homelab.config import HomelabConfig
from homelab.models import Census, Device, EntityState, Observation, WatchState

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
TOKEN = "s3cr3t-token-value"

CFG = HomelabConfig.from_block(
    {
        "home_assistant": {
            "url": "http://192.0.2.5:8123",
            "token": TOKEN,
            "actions": [
                {"service": "light.turn_on", "entities": ["light.kitchen"]},
                {"service": "light.turn_off", "entities": ["light.*"]},
            ],
        },
        "census": {"url": "http://192.0.2.7"},
    }
)
HA_ONLY = HomelabConfig.from_block(
    {"home_assistant": {"url": "http://192.0.2.5:8123", "token": TOKEN}}
)


@pytest.fixture(autouse=True)
def _two_lights(monkeypatch):
    async def states(cfg, **kw):
        return (
            EntityState("light.kitchen", "on", "Kitchen"),
            EntityState("light.hall", "off", "Hall"),
        )

    monkeypatch.setattr(sources, "fetch_ha_states", states)


class Sink:
    """A Telegram stand-in that records messages."""

    def __init__(self, ok=True):
        self.ok = ok
        self.sent: list[str] = []

    async def __call__(self, text):
        self.sent.append(text)
        return self.ok


def device(mac, host="printer-1", ip="192.0.2.10"):
    return Device(mac, ip, host, "bridge", "reachable", True)


def census_obs(*devices, now=T0, when=T0):
    return Observation(
        now=now,
        configured=frozenset({"census"}),
        census=Census(when=when, devices=tuple(devices)),
    )


def script(monkeypatch, *observations):
    """Make sources.observe return the given observations in order."""
    queue = list(observations)
    calls = []

    async def fake(cfg, now, **kw):
        calls.append(now)
        return queue.pop(0)

    monkeypatch.setattr(sources, "observe", fake)
    return calls


CENSUS_CFG = HomelabConfig.from_block({"census": {"url": "http://192.0.2.7"}})


# ─── run_watch ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unconfigured_is_disabled_and_touches_nothing(brain_db, monkeypatch):
    async def explode(*a, **k):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(sources, "observe", explode)
    sink = Sink()
    out = await service.run_watch(brain_db, HomelabConfig.from_block(None), notify=sink)
    assert out == {"status": "disabled"}
    assert sink.sent == []
    assert brain_db.homelab_get("watch") is None
    assert brain_db.homelab_get("health") is None


@pytest.mark.asyncio
async def test_first_run_learns_baseline_without_alerts(brain_db, monkeypatch):
    script(monkeypatch, census_obs(device("00:00:5E:00:53:01")))
    sink = Sink()
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=sink)
    assert out["status"] == "ok" and out["alerts"] == 0
    assert sink.sent == []
    assert "00:00:5E:00:53:01" in brain_db.homelab_get("watch")["known_macs"]


@pytest.mark.asyncio
async def test_new_device_alert_is_one_message(brain_db, monkeypatch):
    script(
        monkeypatch,
        census_obs(device("00:00:5E:00:53:01")),
        census_obs(
            device("00:00:5E:00:53:01"),
            device("00:00:5E:00:53:02", "cam-2", "192.0.2.20"),
            device("00:00:5E:00:53:03", "cam-3", "192.0.2.21"),
        ),
    )
    sink = Sink()
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=sink)
    out = await service.run_watch(
        brain_db, CENSUS_CFG, now=T0 + timedelta(minutes=5), notify=sink
    )
    assert out["alerts"] == 2 and out["delivered"] is True
    assert len(sink.sent) == 1
    lines = sink.sent[0].splitlines()
    assert lines[0] == "Homelab: 2 alert(s)"
    assert len(lines) == 3 and all(line.startswith("- ") for line in lines[1:])
    assert brain_db.homelab_get("outbox") == {"lines": []}


@pytest.mark.asyncio
async def test_failed_fetch_is_recorded_and_state_untouched(brain_db, monkeypatch):
    async def down(cfg, **kw):
        raise UpstreamError("HTTP 401")

    monkeypatch.setattr(sources, "fetch_ha_states", down)
    before = {"known_macs": {}}
    brain_db.homelab_put("watch", before)
    sink = Sink()
    out = await service.run_watch(brain_db, HA_ONLY, now=T0, notify=sink)
    assert out["errors"] == {"ha": "HTTP 401"}
    saved = brain_db.homelab_get("watch")
    assert saved["ha_unavailable_since"] == {} and saved["ha_alerted"] == []
    assert saved["failures"] == {"ha": 1}
    health = brain_db.homelab_get("health")["sources"]["ha"]
    assert health["ok"] is False and health["last_error"] == "HTTP 401"
    assert health["last_success"] is None
    assert sink.sent == []  # one failure is below source_down_after


@pytest.mark.asyncio
async def test_outbox_keeps_undelivered_and_retries(brain_db, monkeypatch):
    script(
        monkeypatch,
        census_obs(device("00:00:5E:00:53:01")),
        census_obs(device("00:00:5E:00:53:01"), device("00:00:5E:00:53:02", "cam-2")),
        census_obs(device("00:00:5E:00:53:01"), device("00:00:5E:00:53:02", "cam-2")),
    )
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink())
    failing = Sink(ok=False)
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=failing)
    assert out["delivered"] is False and len(failing.sent) == 1
    queued = brain_db.homelab_get("outbox")["lines"]
    assert len(queued) == 1 and "cam-2" in queued[0]

    good = Sink()
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=good)
    assert out["alerts"] == 0 and out["queued"] == 1 and out["delivered"] is True
    assert "cam-2" in good.sent[0]
    assert brain_db.homelab_get("outbox") == {"lines": []}


@pytest.mark.asyncio
async def test_notify_raising_counts_as_undelivered(brain_db, monkeypatch):
    script(
        monkeypatch,
        census_obs(device("00:00:5E:00:53:01")),
        census_obs(device("00:00:5E:00:53:01"), device("00:00:5E:00:53:02", "cam-2")),
    )

    async def boom(text):
        raise RuntimeError("telegram down")

    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink())
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=boom)
    assert out["delivered"] is False
    assert len(brain_db.homelab_get("outbox")["lines"]) == 1


@pytest.mark.asyncio
async def test_outbox_is_capped(brain_db, monkeypatch):
    brain_db.homelab_put("outbox", {"lines": [f"old {i}" for i in range(30)]})
    script(monkeypatch, census_obs(device("00:00:5E:00:53:01")))
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink(ok=False))
    assert out["delivered"] is False
    lines = brain_db.homelab_get("outbox")["lines"]
    assert len(lines) == service.OUTBOX_CAP
    assert lines[-1] == "old 29"


@pytest.mark.asyncio
async def test_long_alert_list_is_capped_and_overflow_queued(brain_db, monkeypatch):
    long_lines = [f"{i} " + "x" * 300 for i in range(30)]
    brain_db.homelab_put("outbox", {"lines": long_lines[:20]})
    script(monkeypatch, census_obs(device("00:00:5E:00:53:01")))
    sink = Sink()
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=sink)
    assert out["delivered"] is True
    assert len(sink.sent) == 1 and len(sink.sent[0]) <= service.MESSAGE_CAP
    assert "more follow" in sink.sent[0]
    rest = brain_db.homelab_get("outbox")["lines"]
    shown = sink.sent[0].count("\n- ")
    assert shown + len(rest) == 20


@pytest.mark.asyncio
async def test_concurrent_runs_are_serialized(brain_db, monkeypatch):
    import asyncio

    active = {"now": 0, "max": 0}

    async def slow(cfg, now, **kw):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.01)
        active["now"] -= 1
        return census_obs(device("00:00:5E:00:53:01"))

    monkeypatch.setattr(sources, "observe", slow)
    await asyncio.gather(
        *(service.run_watch(brain_db, CENSUS_CFG, notify=Sink()) for _ in range(3))
    )
    assert active["max"] == 1


# ─── health ─────────────────────────────────────────────────────────


def test_health_disabled_when_nothing_configured(brain_db):
    out = service.health(brain_db, HomelabConfig.from_block(None), detail=True)
    assert out["status"] == "disabled"
    assert all(not s["configured"] for s in out["sources"].values())
    assert out["last_run"] is None


def test_health_degraded_before_first_success(brain_db):
    out = service.health(brain_db, CENSUS_CFG, detail=False)
    assert out["status"] == "degraded"
    assert out["sources"]["census"]["last_success"] is None


@pytest.mark.asyncio
async def test_health_ok_after_success_and_degraded_on_failure(brain_db, monkeypatch):
    script(
        monkeypatch,
        census_obs(device("00:00:5E:00:53:01")),
        Observation(
            now=T0,
            configured=frozenset({"census"}),
            errors={"census": "connection failed"},
        ),
    )
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink())
    ok = service.health(brain_db, CENSUS_CFG, detail=False, now=T0)
    assert ok["status"] == "ok"
    assert ok["sources"]["census"]["last_success"] == T0.isoformat()
    assert ok["last_run"] == T0.isoformat()

    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink())
    bad = service.health(brain_db, CENSUS_CFG, detail=True, now=T0)
    assert bad["status"] == "degraded"
    assert bad["sources"]["census"]["error"] == "connection failed"
    assert bad["sources"]["census"]["failures"] == 1
    # last_success survives the failure
    assert bad["sources"]["census"]["last_success"] == T0.isoformat()


@pytest.mark.asyncio
async def test_health_error_text_only_with_detail_and_no_urls(brain_db, monkeypatch):
    script(
        monkeypatch,
        Observation(
            now=T0,
            configured=frozenset({"census"}),
            errors={"census": "timed out"},
        ),
    )
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink())
    anon = service.health(brain_db, CENSUS_CFG, detail=False)
    assert "error" not in anon["sources"]["census"]
    blob = json.dumps(service.health(brain_db, CENSUS_CFG, detail=True))
    assert "192.0.2" not in blob and TOKEN not in blob


# ─── actions ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_request_denied_when_not_allowlisted():
    sink = Sink()
    reply = await service.request_action(
        CFG, "light.turn_on", "light.bedroom", T0, sink
    )
    assert reply.startswith("Denied")
    assert sink.sent == []


@pytest.mark.asyncio
async def test_request_denied_for_hard_denied_domain():
    sink = Sink()
    reply = await service.request_action(CFG, "lock.unlock", "lock.door", T0, sink)
    assert "never allowed" in reply
    assert sink.sent == []


@pytest.mark.asyncio
async def test_request_without_ha_is_refused():
    reply = await service.request_action(
        CENSUS_CFG, "light.turn_on", "light.kitchen", T0, Sink()
    )
    assert "not configured" in reply


@pytest.mark.asyncio
async def test_code_goes_to_notify_never_the_reply():
    sink = Sink()
    reply = await service.request_action(
        CFG, "light.turn_on", "light.kitchen", T0, sink
    )
    (message,) = sink.sent
    code = message.split("/home confirm ")[1].split("`")[0]
    assert len(code) == 6 and code.isdigit()
    assert "`light.turn_on`" in message and "`light.kitchen`" in message
    assert "2 minutes" in message
    assert code not in reply
    assert "separately" in reply


@pytest.fixture()
def ha_calls(monkeypatch):
    calls = []

    async def fake(cfg, domain, name, entity_id, **kw):
        calls.append((domain, name, entity_id))

    monkeypatch.setattr(sources, "call_ha_service", fake)
    return calls


@pytest.mark.asyncio
async def test_undeliverable_code_is_discarded(ha_calls):
    sink = Sink(ok=False)
    reply = await service.request_action(
        CFG, "light.turn_on", "light.kitchen", T0, sink
    )
    assert "nothing was run" in reply
    code = sink.sent[0].split("/home confirm ")[1].split("`")[0]
    out = await service.confirm_action(CFG, code, T0, Sink())
    assert out.startswith("Invalid") and ha_calls == []


async def _issue(cfg=CFG, service_name="light.turn_on", entity="light.kitchen", at=T0):
    sink = Sink()
    await service.request_action(cfg, service_name, entity, at, sink)
    return sink.sent[0].split("/home confirm ")[1].split("`")[0]


@pytest.mark.asyncio
async def test_confirm_runs_the_call_once(ha_calls):
    code = await _issue()
    out = await service.confirm_action(CFG, code, T0 + timedelta(seconds=30), Sink())
    assert out.startswith("Done")
    assert ha_calls == [("light", "turn_on", "light.kitchen")]
    again = await service.confirm_action(CFG, code, T0 + timedelta(seconds=31), Sink())
    assert again.startswith("That code was already used")
    assert len(ha_calls) == 1


@pytest.mark.asyncio
async def test_confirm_expires_after_ttl(ha_calls):
    code = await _issue()
    out = await service.confirm_action(CFG, code, T0 + timedelta(seconds=121), Sink())
    assert out.startswith("That code was already used or has expired")
    assert ha_calls == []


@pytest.mark.asyncio
async def test_confirm_reauthorizes_against_current_config(ha_calls):
    code = await _issue()
    narrowed = HomelabConfig.from_block(
        {"home_assistant": {"url": "http://192.0.2.5", "token": TOKEN}}
    )
    out = await service.confirm_action(narrowed, code, T0, Sink())
    assert out.startswith("Denied") and ha_calls == []


@pytest.mark.asyncio
async def test_confirm_reports_ha_failure_without_token(monkeypatch):
    async def fail(cfg, *a, **k):
        raise UpstreamError("HTTP 500")

    monkeypatch.setattr(sources, "call_ha_service", fail)
    code = await _issue()
    out = await service.confirm_action(CFG, code, T0, Sink())
    assert "failed" in out and "500" in out and TOKEN not in out


def test_an_alert_message_is_measured_as_telegram_does():
    """One it refuses as too long would block the outbox for good."""
    lines = ["\U0001f525" * 200] * 20
    text, rest = service._compose(lines)
    assert telegram.text_units(text) <= 4096
    assert rest and len(rest) + text.count("\n- ") == len(lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["timed out", "request failed (ReadError)", "HTTP 502", "HTTP 504"]
)
async def test_an_action_with_no_answer_may_have_run(monkeypatch, reason):
    """Calling it failed invites a second toggle, which undoes the first."""

    async def silent(cfg, *a, **k):
        raise UpstreamError(reason)

    monkeypatch.setattr(sources, "call_ha_service", silent)
    out = await service.confirm_action(CFG, await _issue(), T0, Sink())
    assert "failed:" not in out and "Done" not in out
    assert "may or may not have run" in out and "before you ask again" in out


@pytest.mark.asyncio
async def test_bad_codes_outside_window_do_not_lock():
    sink = Sink()
    for minutes in (0, 11, 22):
        out = await service.confirm_action(
            CFG, "000000", T0 + timedelta(minutes=minutes), sink
        )
        assert out == "Invalid or expired code."
    assert sink.sent == []


# ─── review fixes ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_alerts_and_state_are_stored_before_the_send(brain_db, monkeypatch):
    script(
        monkeypatch,
        census_obs(device("00:00:5E:00:53:01")),
        census_obs(device("00:00:5E:00:53:01"), device("00:00:5E:00:53:02", "cam-2")),
    )
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink())
    seen = {}

    async def spy(text):
        seen["outbox"] = brain_db.homelab_get("outbox")["lines"]
        seen["macs"] = brain_db.homelab_get("watch")["known_macs"]
        return True

    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=spy)
    assert any("cam-2" in x for x in seen["outbox"])
    assert "00:00:5E:00:53:02" in seen["macs"]
    assert brain_db.homelab_get("outbox") == {"lines": []}


@pytest.mark.asyncio
async def test_a_large_pass_goes_out_whole_while_telegram_works(brain_db, monkeypatch):
    """The first lines are the most urgent: a source down, unreadable state."""
    known = [device("00:00:5E:00:53:01")]
    many = [findings.Alert("census", str(i), f"alert {i:02}") for i in range(30)]
    script(monkeypatch, census_obs(*known), census_obs(*known))
    monkeypatch.setattr(
        findings, "evaluate", lambda state, *a, **k: (WatchState(), many)
    )
    sink = Sink()
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=sink)
    assert out["delivered"] is True and out["dropped"] == 0
    assert [a.text for a in many if a.text not in sink.sent[0]] == []
    # Not sent, the same pass is capped and what fell off is on the alert log.
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink(ok=False))
    assert out["dropped"] == 11
    assert len(brain_db.homelab_get("outbox")["lines"]) == service.OUTBOX_CAP


@pytest.mark.asyncio
async def test_outbox_overflow_keeps_a_note_and_counts(brain_db, monkeypatch, caplog):
    brain_db.homelab_put("outbox", {"lines": [f"old {i}" for i in range(30)]})
    script(monkeypatch, census_obs(device("00:00:5E:00:53:01")))
    with caplog.at_level("WARNING", logger="clawrange.homelab"):
        out = await service.run_watch(
            brain_db, CENSUS_CFG, now=T0, notify=Sink(ok=False)
        )
    lines = brain_db.homelab_get("outbox")["lines"]
    assert out["dropped"] == 11
    assert (
        lines[0]
        == "11 older homelab alerts left out here; a catch-up message lists them"
    )
    assert lines[-1] == "old 29" and len(lines) == service.OUTBOX_CAP
    assert "dropped 11" in caplog.text


@pytest.mark.asyncio
async def test_alerts_that_fell_out_of_the_outbox_are_caught_up(brain_db, monkeypatch):
    """The outbox no longer holds them, so its next message cannot stand for
    them in the alert log: they get rows of their own."""
    brain_db.homelab_put("outbox", {"lines": [f"old {i:02}" for i in range(30)]})
    script(monkeypatch, *[census_obs(device("00:00:5E:00:53:01"))] * 3)
    for _ in range(2):  # the second pass drops nothing new
        await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink(ok=False))
    sent = Sink()
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=sent)
    monkeypatch.setattr("telegram.notify_if_up", sent)
    later = datetime.now(UTC) + timedelta(minutes=15)
    for _ in range(2):  # at most ten per summary
        await alert_catchup.catch_up(brain_db, now=later)
    text = "\n".join(sent.sent)
    assert [i for i in range(30) if text.count(f"old {i:02}") != 1] == []
    assert brain_db.count_alerts(delivered=False) == 0


@pytest.mark.asyncio
async def test_repeated_overflow_adds_up_the_dropped_count(brain_db, monkeypatch):
    lines = ["11 older homelab alerts dropped; see /net"]
    lines += [f"old {i}" for i in range(20)]
    brain_db.homelab_put("outbox", {"lines": lines})
    script(monkeypatch, census_obs(device("00:00:5E:00:53:01")))
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink(ok=False))
    assert out["dropped"] == 12  # the old note's 11 plus one line
    stored = brain_db.homelab_get("outbox")["lines"]
    assert stored[0].startswith("12 older homelab alerts left out")


@pytest.mark.asyncio
async def test_unreadable_state_alerts_once_and_relearns(brain_db, monkeypatch, caplog):
    brain_db._conn.execute("INSERT INTO homelab_state VALUES ('watch', '[1]', 'x')")
    script(
        monkeypatch,
        census_obs(device("00:00:5E:00:53:01")),
        census_obs(device("00:00:5E:00:53:01")),
    )
    sink = Sink()
    with caplog.at_level("ERROR", logger="clawrange.homelab"):
        out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=sink)
    assert "unreadable" in caplog.text
    assert out["alerts"] == 1
    assert "homelab watch state was unreadable; relearning baselines" in sink.sent[0]
    assert "00:00:5E:00:53:01" in brain_db.homelab_get("watch")["known_macs"]
    sink2 = Sink()
    out = await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=sink2)
    assert out["alerts"] == 0 and sink2.sent == []


@pytest.mark.asyncio
async def test_unreadable_overrides_alert_once_and_show_in_health(
    brain_db, monkeypatch, caplog
):
    """The profile's values apply again, which can bring back alerts the owner
    had turned off or loosen a threshold: say so."""
    known = census_obs(device("00:00:5E:00:53:01"))
    script(monkeypatch, known, known, known, known)

    async def run():
        sink = Sink()
        await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=sink)
        health = service.health(brain_db, CENSUS_CFG, detail=False, now=T0)
        return sink.sent, "settings_unreadable" in health["problems"]

    def store(value):
        brain_db._conn.execute(
            "INSERT OR REPLACE INTO homelab_state VALUES ('settings', ?, 'x')", (value,)
        )

    store("{bad")
    with caplog.at_level("ERROR", logger="clawrange.homelab"):
        sent, bad = await run()
    assert bad and len(sent) == 1 and "monitoring changes" in sent[0]
    assert "settings" in caplog.text
    assert await run() == ([], True)  # told once, still a problem
    assert brain_db.homelab_load("settings") == (None, True)  # kept to look at
    brain_db.homelab_put("settings", {})
    assert await run() == ([], False)
    store("[]")
    sent, bad = await run()
    assert bad and len(sent) == 1  # damaged again


@pytest.mark.asyncio
async def test_absent_state_is_not_reported_as_unreadable(brain_db, monkeypatch):
    script(monkeypatch, census_obs(device("00:00:5E:00:53:01")))
    sink = Sink()
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=sink)
    assert sink.sent == []


@pytest.mark.asyncio
async def test_health_degrades_when_the_watch_stops_running(brain_db, monkeypatch):
    script(monkeypatch, census_obs(device("00:00:5E:00:53:01")))
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink())
    soon = service.health(
        brain_db, CENSUS_CFG, detail=False, now=T0 + timedelta(minutes=14)
    )
    assert soon["status"] == "ok"
    late = service.health(
        brain_db, CENSUS_CFG, detail=False, now=T0 + timedelta(minutes=16)
    )
    assert late["status"] == "degraded" and "watch_stalled" in late["problems"]


@pytest.mark.asyncio
async def test_health_degrades_when_the_census_is_stale(brain_db, monkeypatch):
    script(
        monkeypatch,
        census_obs(device("00:00:5E:00:53:01"), when=T0 - timedelta(hours=14)),
    )
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink())
    out = service.health(brain_db, CENSUS_CFG, detail=False, now=T0)
    assert out["status"] == "degraded" and "census_stale" in out["problems"]
    assert out["sources"]["census"]["ok"] is True


@pytest.mark.asyncio
async def test_census_part_errors_show_in_detail_health_only(brain_db, monkeypatch):
    obs = census_obs(device("00:00:5E:00:53:01"))
    obs = Observation(
        now=T0,
        configured=obs.configured,
        census=obs.census,
        errors={"census.ports": "HTTP 500"},
    )
    script(monkeypatch, obs)
    await service.run_watch(brain_db, CENSUS_CFG, now=T0, notify=Sink())
    full = service.health(brain_db, CENSUS_CFG, detail=True, now=T0)
    anon = service.health(brain_db, CENSUS_CFG, detail=False, now=T0)
    assert full["sources"]["census"]["part_errors"] == {"ports": "HTTP 500"}
    assert "part_errors" not in anon["sources"]["census"]
    assert full["status"] == "degraded"


def test_incomplete_source_is_flagged_in_health(brain_db):
    cfg = HomelabConfig.from_block({"home_assistant": {"url": "http://192.0.2.5"}})
    out = service.health(brain_db, cfg, detail=False, now=T0)
    ha = out["sources"]["ha"]
    assert ha["configured"] is False and ha["ok"] is None and ha["incomplete"] is True
    assert out["status"] == "degraded"
    assert "incomplete" not in out["sources"]["kuma"]


@pytest.mark.asyncio
async def test_unknown_entity_gets_no_code():
    cfg = HomelabConfig.from_block(
        {
            "home_assistant": {
                "url": "http://192.0.2.5",
                "token": TOKEN,
                "actions": [{"service": "light.turn_on", "entities": ["light.*"]}],
            }
        }
    )
    sink = Sink()
    reply = await service.request_action(
        cfg, "light.turn_on", "light.nowhere", T0, sink
    )
    assert reply.startswith("Denied") and "no entity" in reply
    assert sink.sent == []


@pytest.mark.asyncio
async def test_unreadable_ha_means_no_code(monkeypatch):
    async def down(cfg, **kw):
        raise UpstreamError("HTTP 502")

    monkeypatch.setattr(sources, "fetch_ha_states", down)
    sink = Sink()
    reply = await service.request_action(
        CFG, "light.turn_on", "light.kitchen", T0, sink
    )
    assert "nothing was run" in reply and "502" in reply and sink.sent == []


@pytest.mark.asyncio
async def test_notify_exception_is_logged_with_traceback(caplog):
    async def boom(text):
        raise RuntimeError("telegram down")

    with caplog.at_level("ERROR", logger="clawrange.homelab"):
        assert await service._send(boom, "x") is False
    assert caplog.records[0].exc_info is not None


def test_bad_local_file_degrades_health_without_leaking_detail(brain_db, tmp_path):
    cfg = HomelabConfig.from_block(
        {"home_assistant": {"local_file": str(tmp_path / "missing.yaml")}}
    )
    anon = service.health(brain_db, cfg, detail=False, now=T0)
    assert anon["status"] == "degraded"
    assert "ha_local_file" in anon["problems"]
    assert "local_error" not in anon["sources"]["ha"]
    full = service.health(brain_db, cfg, detail=True, now=T0)
    assert "cannot be read" in full["sources"]["ha"]["local_error"]
    assert str(tmp_path) not in json.dumps(full)


# ─── wrong codes: per-request attempts, no global lockout (TR-032) ────


@pytest.mark.asyncio
async def test_three_wrong_codes_cancel_the_pending_action(ha_calls):
    sink = Sink()
    code = await _issue()
    wrong = "000000" if code != "000000" else "111111"
    for i in range(2):
        out = await service.confirm_action(CFG, wrong, T0 + timedelta(seconds=i), sink)
        assert out == "Invalid or expired code."
    out = await service.confirm_action(CFG, wrong, T0 + timedelta(seconds=3), sink)
    assert "cancelled" in out
    assert len(sink.sent) == 1 and "cancelled" in sink.sent[0]
    # the cancelled code is gone, and running it now does nothing
    out = await service.confirm_action(CFG, code, T0 + timedelta(seconds=4), sink)
    assert out == "That code was already used or has expired."
    assert ha_calls == []
    # no lockout: the owner asks again and the new code works at once
    fresh = await _issue(at=T0 + timedelta(seconds=30))
    out = await service.confirm_action(CFG, fresh, T0 + timedelta(seconds=31), sink)
    assert out.startswith("Done")


@pytest.mark.asyncio
async def test_wrong_codes_with_nothing_pending_lock_nobody_out(ha_calls):
    sink = Sink()
    for i in range(10):
        out = await service.confirm_action(CFG, f"00000{i % 10}", T0, sink)
        assert out == "Invalid or expired code."
    assert sink.sent == []
    code = await _issue(at=T0 + timedelta(seconds=1))
    out = await service.confirm_action(CFG, code, T0 + timedelta(seconds=2), sink)
    assert out.startswith("Done")


@pytest.mark.asyncio
async def test_replayed_code_counts_no_attempt(ha_calls):
    sink = Sink()
    code = await _issue()
    assert (await service.confirm_action(CFG, code, T0, sink)).startswith("Done")
    pending = await _issue(at=T0 + timedelta(seconds=10))
    for i in range(5):
        out = await service.confirm_action(
            CFG, code, T0 + timedelta(seconds=11 + i), sink
        )
        assert out == "That code was already used or has expired."
    assert sink.sent == []
    out = await service.confirm_action(CFG, pending, T0 + timedelta(seconds=20), sink)
    assert out.startswith("Done")


@pytest.mark.asyncio
async def test_expired_action_code_is_refused(ha_calls):
    code = await _issue()
    out = await service.confirm_action(
        CFG, code, T0 + actions.CODE_TTL + timedelta(seconds=1), Sink()
    )
    assert out == "That code was already used or has expired."
    assert ha_calls == []


@pytest.mark.asyncio
async def test_failed_cancellation_notice_is_logged(caplog):
    await _issue()
    with caplog.at_level("WARNING", logger="clawrange.homelab"):
        for i in range(3):
            await service.confirm_action(CFG, f"99999{i}", T0, Sink(ok=False))
    assert "cancellation notice" in caplog.text


@pytest.mark.asyncio
async def test_requests_are_rate_limited(ha_calls):
    await _issue()
    sink = Sink()
    out = await service.request_action(
        CFG, "light.turn_on", "light.kitchen", T0 + timedelta(seconds=5), sink
    )
    assert "wait" in out and "Nothing was run" in out and sink.sent == []


@pytest.mark.asyncio
async def test_eviction_of_a_pending_code_is_logged(caplog):
    with caplog.at_level("WARNING", logger="clawrange.homelab.actions"):
        for i in range(6):
            await _issue(at=T0 + timedelta(seconds=10 * i))
    assert "dropped the oldest unredeemed" in caplog.text


@pytest.mark.asyncio
async def test_cancelled_actions_are_counted_and_logged_as_homelab(monkeypatch):
    """The label is set where the notice is sent, not left to the caller."""
    rows = []

    async def delivered(text):
        return True

    monkeypatch.setattr(telegram, "_send", delivered)
    monkeypatch.setattr(telegram, "_alert_sink", lambda *row: rows.append(row))
    codes = [await _issue(at=T0 + timedelta(seconds=10 * i)) for i in range(2)]
    wrong = next(c for c in ("000000", "111111", "222222") if c not in codes)
    for _ in range(3):
        await service.confirm_action(CFG, wrong, T0 + timedelta(seconds=20))
    [(source, text, sent)] = rows
    assert (source, sent) == ("homelab", True)
    assert "2 pending `/home` actions" in text and "were cancelled" in text
