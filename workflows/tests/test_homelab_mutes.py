"""Homelab snooze and quiet mode (TR-031). Synthetic data only."""

from datetime import UTC, datetime, timedelta

import pytest

from errors import UpstreamError
from homelab import service, sources
from homelab.config import HomelabConfig
from homelab.models import EntityState, Monitor, Observation

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
HA = {"url": "http://192.0.2.5:8123", "token": "t0ken-value"}
KUMA = {"url": "https://192.0.2.6", "slug": "home"}
CFG = HomelabConfig.from_block({"home_assistant": HA, "kuma": KUMA})
KUMA_ONLY = HomelabConfig.from_block({"kuma": KUMA})
MONITORS = (Monitor("1", "Router", 1), Monitor("2", "nas.local", 1))


@pytest.fixture(autouse=True)
def live(monkeypatch):
    """HA and Kuma answer; a test can make either fail."""
    state = {"ha": True, "kuma": True, "monitors": MONITORS}

    async def ha_states(cfg, **kw):
        if not state["ha"]:
            raise UpstreamError("HTTP 502")
        return (EntityState("media_player.lg_tv", "unavailable", "LG TV"),)

    async def kuma(cfg, **kw):
        if not state["kuma"]:
            raise UpstreamError("timed out")
        return state["monitors"]

    monkeypatch.setattr(sources, "fetch_ha_states", ha_states)
    monkeypatch.setattr(sources, "fetch_kuma", kuma)
    return state


async def snooze(brain_db, target, minutes=60, now=T0, cfg=CFG):
    return await service.snooze(brain_db, cfg, target, minutes, now)


async def key(brain_db, target):
    return (await snooze(brain_db, target))["key"]


# ─── resolving a target ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_snooze_resolves_entities_and_monitors(brain_db):
    assert await key(brain_db, "media_player.LG_TV") == "ha:media_player.lg_tv"
    assert await key(brain_db, "router") == "kuma:1"
    # A monitor named like an entity id is found as a monitor first.
    assert await key(brain_db, "nas.local") == "kuma:2"
    assert await key(brain_db, "kuma:2") == "kuma:2"
    assert await key(brain_db, "ha:media_player.lg_tv") == "ha:media_player.lg_tv"


@pytest.mark.asyncio
async def test_snooze_refuses_an_entity_home_assistant_does_not_have(brain_db):
    with pytest.raises(ValueError, match="no entity"):
        await snooze(brain_db, "light.kitchn")
    assert service.mutes_view(brain_db, T0)["snoozed"] == []


@pytest.mark.asyncio
async def test_snooze_while_ha_is_down_takes_only_entities_the_watch_holds(
    brain_db, live
):
    live["ha"] = False
    with pytest.raises(ValueError, match="Could not read Home Assistant"):
        await snooze(brain_db, "media_player.lg_tv")
    brain_db.homelab_put(
        "watch", {"ha_unavailable_since": {"media_player.lg_tv": T0.isoformat()}}
    )
    assert await key(brain_db, "media_player.lg_tv") == "ha:media_player.lg_tv"


@pytest.mark.asyncio
async def test_snooze_while_kuma_is_down_takes_a_known_monitor_id(brain_db, live):
    live["kuma"] = False
    with pytest.raises(ValueError, match="Could not read Uptime Kuma"):
        await snooze(brain_db, "Router")
    brain_db.homelab_put("watch", {"kuma_status": {"1": 0}})
    assert await key(brain_db, "1") == "kuma:1"


@pytest.mark.asyncio
async def test_two_monitors_with_one_name_are_refused(brain_db, live):
    live["monitors"] = (Monitor("1", "NAS", 1), Monitor("2", "nas", 1))
    with pytest.raises(ValueError, match="More than one"):
        await snooze(brain_db, "NAS")


@pytest.mark.asyncio
async def test_kuma_only_profile_refuses_an_entity(brain_db):
    with pytest.raises(ValueError, match="Home Assistant is not configured"):
        await snooze(brain_db, "ha:light.kitchen", cfg=KUMA_ONLY)


@pytest.mark.parametrize(
    "target", ["", "   ", None, 5, "x" * (service.TARGET_MAX_CHARS + 1)]
)
@pytest.mark.asyncio
async def test_bad_targets_are_refused(brain_db, target):
    with pytest.raises(ValueError):
        await snooze(brain_db, target)


# ─── minutes, expiry and caps ───────────────────────────────────────


@pytest.mark.parametrize("minutes", [True, False, -1, 1.5, "30", None])
@pytest.mark.asyncio
async def test_minutes_must_be_a_whole_number_in_range(brain_db, minutes):
    with pytest.raises(ValueError):
        await snooze(brain_db, "router", minutes)
    with pytest.raises(ValueError):
        await service.quiet(brain_db, minutes, T0)


@pytest.mark.asyncio
async def test_upper_bounds_are_inclusive(brain_db):
    await snooze(brain_db, "router", service.SNOOZE_MAX_MINUTES)
    with pytest.raises(ValueError):
        await snooze(brain_db, "router", service.SNOOZE_MAX_MINUTES + 1)
    await service.quiet(brain_db, service.QUIET_MAX_MINUTES, T0)
    await service.quiet(brain_db, 0, T0)
    with pytest.raises(ValueError):
        await service.quiet(brain_db, service.QUIET_MAX_MINUTES + 1, T0)


@pytest.mark.asyncio
async def test_snooze_and_quiet_expire(brain_db):
    await snooze(brain_db, "router", 1)
    await service.quiet(brain_db, 1, T0)
    assert service.active_mutes(brain_db, T0) == frozenset({"kuma:1", "*"})
    later = T0 + timedelta(minutes=2)
    assert service.active_mutes(brain_db, later) == frozenset()
    assert service.mutes_view(brain_db, later) == {
        "quiet_until": None,
        "snoozed": [],
    }


def test_a_naive_stored_time_is_read_as_utc(brain_db):
    until = (T0 + timedelta(minutes=5)).replace(tzinfo=None).isoformat()
    brain_db.homelab_put("mutes", {"targets": {"kuma:1": {"until": until}}})
    assert service.active_mutes(brain_db, T0) == frozenset({"kuma:1"})
    assert service.active_mutes(brain_db, T0 + timedelta(minutes=6)) == frozenset()


@pytest.mark.asyncio
async def test_snooze_targets_are_capped(brain_db, live):
    live["monitors"] = tuple(
        Monitor(str(n), f"m{n}", 1) for n in range(service.SNOOZE_MAX_TARGETS + 1)
    )
    for n in range(service.SNOOZE_MAX_TARGETS):
        await snooze(brain_db, f"m{n}")
    await snooze(brain_db, "m0", 120)  # renewing one is not a new one
    with pytest.raises(ValueError, match="snoozes already"):
        await snooze(brain_db, f"m{service.SNOOZE_MAX_TARGETS}")


@pytest.mark.asyncio
async def test_quiet_cannot_be_stretched_past_four_hours(brain_db):
    await service.quiet(brain_db, 240, T0)
    with pytest.raises(ValueError, match="from when it started"):
        await service.quiet(brain_db, 240, T0 + timedelta(minutes=60))
    out = await service.quiet(brain_db, 180, T0 + timedelta(minutes=60))
    assert out["quiet_until"] == (T0 + timedelta(minutes=240)).isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["by hand", "by time"])
async def test_a_new_quiet_stretch_needs_a_watch_pass_in_between(
    brain_db, monkeypatch, ended
):
    """Ending and restarting it would else keep held alerts back for good."""

    async def observe(cfg, now, **kw):
        return kuma_obs(1, now)

    monkeypatch.setattr(sources, "observe", observe)

    def at(minutes):
        return T0 + timedelta(minutes=minutes)

    await service.quiet(brain_db, 240, T0)
    await service.run_watch(brain_db, KUMA_ONLY, now=at(235), notify=Sink())
    if ended == "by hand":
        await service.quiet(brain_db, 0, at(239))
        await service.quiet(brain_db, 0, at(240))  # ending it twice changes nothing
    await snooze(brain_db, "Router", now=at(240))  # rewrites the same row
    with pytest.raises(ValueError, match="next watch pass"):
        await service.quiet(brain_db, 240, at(241))
    await service.run_watch(brain_db, KUMA_ONLY, now=at(242), notify=Sink())
    out = await service.quiet(brain_db, 240, at(243))
    assert out["quiet_until"] == at(483).isoformat()


@pytest.mark.asyncio
async def test_quiet_ended_early_can_go_on_within_its_four_hours(brain_db):
    await service.quiet(brain_db, 30, T0)
    await service.quiet(brain_db, 0, T0 + timedelta(minutes=10))
    out = await service.quiet(brain_db, 60, T0 + timedelta(minutes=12))
    assert out["quiet_until"] == (T0 + timedelta(minutes=72)).isoformat()


@pytest.mark.asyncio
async def test_a_stopped_watch_does_not_block_a_later_quiet_stretch(brain_db):
    await service.quiet(brain_db, 240, T0)
    next_day = T0 + timedelta(hours=20)
    out = await service.quiet(brain_db, 240, next_day)
    assert out["quiet_until"] == (next_day + timedelta(hours=4)).isoformat()


# ─── the watch ──────────────────────────────────────────────────────


class Sink:
    def __init__(self):
        self.sent: list[str] = []

    async def __call__(self, text):
        self.sent.append(text)
        return True


def kuma_obs(status, now):
    return Observation(
        now=now, configured=frozenset({"kuma"}), kuma=(Monitor("1", "Router", status),)
    )


@pytest.mark.asyncio
async def test_watch_holds_a_down_monitor_in_quiet_mode_and_sends_it_after(
    brain_db, monkeypatch
):
    passes = iter([kuma_obs(1, T0), kuma_obs(0, T0), kuma_obs(0, T0)])

    async def observe(cfg, now, **kw):
        return next(passes)

    monkeypatch.setattr(sources, "observe", observe)
    sink = Sink()
    await service.run_watch(brain_db, KUMA_ONLY, now=T0, notify=sink)
    await service.quiet(brain_db, 30, T0)
    out = await service.run_watch(brain_db, KUMA_ONLY, now=T0, notify=sink)
    assert sink.sent == [] and out["alerts"] == 0
    after = T0 + timedelta(minutes=31)
    await service.run_watch(brain_db, KUMA_ONLY, now=after, notify=sink)
    assert any("Router is DOWN" in text for text in sink.sent)


@pytest.mark.asyncio
async def test_quiet_mode_drops_whatever_alert_is_left(brain_db, monkeypatch):
    """The backstop: an alert evaluate still makes in quiet mode is held."""
    from homelab import findings
    from homelab.models import Alert, WatchState

    def evaluate(state, obs, cfg, muted=frozenset(), offline=False):
        return WatchState(), [Alert("kuma", "k", "something")]

    async def observe(cfg, now, **kw):
        return kuma_obs(1, now)

    monkeypatch.setattr(findings, "evaluate", evaluate)
    monkeypatch.setattr(sources, "observe", observe)
    await service.quiet(brain_db, 30, T0)
    sink = Sink()
    out = await service.run_watch(brain_db, KUMA_ONLY, now=T0, notify=sink)
    assert out["suppressed"] == 1 and sink.sent == []


# ─── ending a snooze without its source ─────────────────────────────


@pytest.mark.asyncio
async def test_a_snooze_ends_while_its_source_is_down(brain_db, live):
    for target in ("media_player.lg_tv", "Router", "nas.local"):
        await snooze(brain_db, target)
    live["ha"] = live["kuma"] = False
    assert (await snooze(brain_db, "media_player.LG_TV", 0))["until"] is None
    await snooze(brain_db, "kuma:router", 0)
    await snooze(brain_db, "kuma:2", 0)
    assert service.mutes_view(brain_db, T0)["snoozed"] == []


@pytest.mark.asyncio
async def test_a_snooze_ends_after_its_monitor_was_removed(brain_db, live):
    live["monitors"] = (Monitor("7", "back_up", 1), *MONITORS)
    await snooze(brain_db, "back_up")
    live["monitors"] = MONITORS
    shown = service.mutes_view(brain_db, T0)["snoozed"][0]["target"]
    assert (await snooze(brain_db, shown, 0))["key"] == "kuma:7"
    assert service.mutes_view(brain_db, T0)["snoozed"] == []


@pytest.mark.asyncio
async def test_ending_one_of_two_snoozes_with_a_shared_name_asks_the_source(
    brain_db, live
):
    live["monitors"] = (Monitor("1", "nas", 1), Monitor("2", "NAS", 1))
    await snooze(brain_db, "kuma:1")
    await snooze(brain_db, "kuma:2")
    with pytest.raises(ValueError, match="More than one"):
        await snooze(brain_db, "nas", 0)
    assert len(service.mutes_view(brain_db, T0)["snoozed"]) == 2


@pytest.mark.asyncio
async def test_ending_a_snooze_that_is_not_there_does_not_blame_the_target(
    brain_db, live
):
    live["ha"] = False
    with pytest.raises(ValueError, match="Could not read Home Assistant"):
        await snooze(brain_db, "ha:sensor.a", 0)
