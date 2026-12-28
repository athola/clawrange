"""Both LAN sources silent at once while the internet works (TR-033): one
alert that names the likely causes, instead of one outage per source."""

from datetime import UTC, datetime

import httpx
import pytest

from errors import http_reason
from homelab import findings
from homelab.models import EntityState, Monitor, Observation, WatchConfig, WatchState

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
BOTH = frozenset({"ha", "kuma"})
GONE = "connection failed"


def look(state, ha="", kuma="", *, configured=BOTH, **kw):
    """One pass; a non-empty argument is that source's error."""
    errors = {k: v for k, v in (("ha", ha), ("kuma", kuma)) if v}
    obs = Observation(
        now=T0,
        configured=configured,
        ha=None if ha else (EntityState("light.a", "on", "A"),),
        kuma=None if kuma or "kuma" not in configured else (Monitor("1", "R", 1),),
        errors=errors,
    )
    new, alerts = findings.evaluate(state, obs, WatchConfig(), **kw)
    return new, [a.text for a in alerts]


def passes(state, n, *args, **kw):
    out = []
    for _ in range(n):
        state, texts = look(state, *args, **kw)
        out += texts
    return state, out


@pytest.fixture()
def state():
    return look(WatchState())[0]


def test_both_silent_is_one_alert(state):
    state, texts = passes(state, 6, GONE, "timed out")
    assert len(texts) == 1
    assert "Home Assistant and Uptime Kuma" in texts[0]
    assert "another network" in texts[0] and "internet works" in texts[0]


def test_both_back_is_one_line(state):
    state, _ = passes(state, 3, GONE, GONE)
    state, texts = passes(state, 2)
    assert texts == ["Home Assistant and Uptime Kuma are back."]


def test_one_back_before_the_other_is_named(state):
    state, _ = passes(state, 3, GONE, GONE)
    state, texts = look(state, "", GONE)
    assert texts == ["Home Assistant is back."]
    assert look(state)[1] == ["Uptime Kuma is back."]


def test_one_silent_source_is_still_its_own_outage(state):
    _, texts = passes(state, 3, GONE)
    assert len(texts) == 1 and "Home Assistant is unreachable" in texts[0]


def test_streaks_one_pass_apart_still_make_one_alert(state):
    state, _ = look(state, GONE)
    _, texts = passes(state, 5, GONE, GONE)
    assert len(texts) == 1 and "Home Assistant and Uptime Kuma" in texts[0]


def test_the_second_source_to_fail_alerts_by_itself(state):
    state, _ = passes(state, 3, GONE)
    _, texts = passes(state, 3, GONE, GONE)
    assert len(texts) == 1 and "Uptime Kuma is unreachable" in texts[0]


def test_a_source_that_answers_with_an_error_is_not_lumped_in(state):
    _, texts = passes(state, 3, "HTTP 401", GONE)
    assert len(texts) == 2 and "rejected the credentials" in texts[0]


def test_a_single_configured_source_is_unchanged():
    only = frozenset({"ha"})
    state = look(WatchState(), configured=only)[0]
    _, texts = passes(state, 3, GONE, configured=only)
    assert "Home Assistant is unreachable" in texts[0]


def test_quiet_mode_puts_the_joint_alert_off(state):
    quiet = frozenset({findings.MUTE_ALL})
    state, texts = passes(state, 5, GONE, GONE, muted=quiet)
    assert texts == []
    _, texts = look(state, GONE, GONE)
    assert len(texts) == 1 and "another network" in texts[0]


def test_one_blip_does_not_turn_an_outage_into_a_joint_alert(state):
    """Home Assistant's streak alone must not speak for Kuma as well."""
    state, _ = passes(state, 2, GONE)
    state, first = look(state, GONE, GONE)
    state, second = look(state, GONE)
    assert first == []
    assert len(second) == 1 and "Home Assistant is unreachable" in second[0]


def test_the_joint_alert_waits_for_both_streaks(state):
    state, _ = look(state, GONE)
    state, early = passes(state, 2, GONE, GONE)
    _, due = look(state, GONE, GONE)
    assert early == [] and "(3 failed checks in a row)" in due[0]


def test_an_offline_machine_raises_no_joint_alert(state):
    _, texts = passes(state, 6, GONE, GONE, offline=True)
    assert texts == []


def test_a_silent_census_never_means_this_machine_is_offline():
    """It is on an internal Docker network, which needs no internet."""
    obs = Observation(now=T0, configured=frozenset({"census"}), errors={"census": GONE})
    assert findings.unanswered(obs) is False


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectTimeout("x"),
        httpx.ConnectError("x"),
        httpx.ReadError("x"),
        httpx.RemoteProtocolError("x"),
    ],
)
def test_the_reasons_for_no_answer_are_recognised(exc):
    """``unanswered`` reads the wording ``http_reason`` writes."""
    obs = Observation(
        now=T0, configured=frozenset({"ha"}), errors={"ha": http_reason(exc)}
    )
    assert findings.unanswered(obs) is True
