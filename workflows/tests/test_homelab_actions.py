"""Action policy: allowlist, hard denies and confirmation codes."""

from datetime import UTC, datetime, timedelta

import pytest

from homelab.actions import (
    HARD_DENY_DOMAINS,
    ActionRule,
    authorize,
    new_codes,
    parse_rules,
)
from homelab.codes import InvalidCode, Throttled

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

RULES = parse_rules(
    [
        {"service": "light.turn_on", "entities": ["light.lamp", "light.*"]},
        {"service": "light.turn_off", "entities": ["light.lamp"]},
        {"service": "script.turn_on", "entities": ["script.goodnight"]},
    ]
)


# ─── parse_rules ────────────────────────────────────────────────────


def test_parse_rules_valid():
    assert RULES[0] == ActionRule("light.turn_on", ("light.lamp", "light.*"))
    assert len(RULES) == 3


def test_parse_rules_empty_and_none():
    assert parse_rules([]) == ()
    assert parse_rules(None) == ()


@pytest.mark.parametrize(
    "bad",
    [
        "light.turn_on",
        [{"service": "light.turn_on"}],
        [{"entities": ["light.a"]}],
        [{"service": "turn_on", "entities": ["light.a"]}],
        [{"service": "light.turn_on", "entities": []}],
        [{"service": "light.turn_on", "entities": "light.a"}],
        [{"service": "light.turn_on", "entities": ["light.a"], "extra": 1}],
        [{"service": "light.turn_on", "entities": ["*"]}],
        [{"service": "light.turn_on", "entities": ["*.*"]}],
        [{"service": "light.turn_on", "entities": ["light.k*"]}],
        [{"service": "light.turn_on", "entities": ["script.*"]}],
        [{"service": "light.turn_on", "entities": ["automation.*"]}],
        [{"service": "script.turn_on", "entities": ["script.*"]}],
        [{"service": "light.turn_on", "entities": ["Light.A"]}],
        ["not a dict"],
    ],
)
def test_parse_rules_rejects_malformed(bad):
    with pytest.raises(ValueError):
        parse_rules(bad)


@pytest.mark.parametrize("domain", sorted(HARD_DENY_DOMAINS))
def test_parse_rules_rejects_hard_denied_domains(domain):
    with pytest.raises(ValueError):
        parse_rules([{"service": f"{domain}.do_it", "entities": ["light.a"]}])
    with pytest.raises(ValueError):
        parse_rules([{"service": "light.turn_on", "entities": [f"{domain}.x"]}])


def test_hard_deny_list_matches_spec():
    assert HARD_DENY_DOMAINS == frozenset(
        {
            "lock",
            "cover",
            "alarm_control_panel",
            "valve",
            "siren",
            "camera",
            "homeassistant",
            "hassio",
            "shell_command",
            "rest_command",
            "python_script",
            "pyscript",
            "recorder",
            "system_log",
        }
    )


def test_script_and_automation_exact_ids_are_allowed():
    rules = parse_rules(
        [
            {"service": "script.turn_on", "entities": ["script.goodnight"]},
            {"service": "automation.trigger", "entities": ["automation.porch"]},
        ]
    )
    assert authorize(rules, "automation.trigger", "automation.porch") is None


# ─── authorize ──────────────────────────────────────────────────────


def test_authorize_exact_and_domain_glob():
    assert authorize(RULES, "light.turn_on", "light.lamp") is None
    assert authorize(RULES, "light.turn_on", "light.kitchen") is None
    assert authorize(RULES, "script.turn_on", "script.goodnight") is None


def test_authorize_denies_unlisted_service_or_entity():
    assert authorize(RULES, "light.toggle", "light.lamp")
    assert authorize(RULES, "light.turn_off", "light.kitchen")
    assert authorize(RULES, "script.turn_on", "script.other")
    assert authorize(RULES, "switch.turn_on", "light.lamp")


def test_authorize_empty_rules_deny_everything():
    assert authorize((), "light.turn_on", "light.lamp")


@pytest.mark.parametrize("domain", sorted(HARD_DENY_DOMAINS))
def test_authorize_hard_deny_even_if_rule_matches(domain):
    forced = (ActionRule(f"{domain}.go", (f"{domain}.x",)),)
    assert authorize(forced, f"{domain}.go", f"{domain}.x")
    mixed = (ActionRule("light.turn_on", (f"{domain}.x",)),)
    assert authorize(mixed, "light.turn_on", f"{domain}.x")


def test_authorize_glob_on_script_in_hand_built_rule_is_ignored():
    forced = (ActionRule("script.turn_on", ("script.*",)),)
    assert authorize(forced, "script.turn_on", "script.anything")


@pytest.mark.parametrize(
    ("service", "entity"),
    [
        ("light.turn_on", "light.lamp\nlock.front"),
        ("light", "light.lamp"),
        ("light.turn_on", "lamp"),
        ("", ""),
        ("light.turn_on", "LIGHT.lamp"),
    ],
)
def test_authorize_rejects_malformed_ids(service, entity):
    assert authorize(RULES, service, entity)


def test_denial_reason_does_not_echo_markdown_specials():
    reason = authorize(RULES, "shell_command.run", "light.lamp")
    assert reason
    assert "_" not in reason.replace("\\_", "")


# ─── new_codes: the HA action code store ───────────────────────────
# Codes are 10 s apart where several are issued: the store limits sends.

LAMP = ("light.turn_on", "light.lamp")


def _gap(i: int) -> datetime:
    return T0 + timedelta(seconds=10 * i)


def test_issue_returns_six_digit_code_and_redeem_is_single_use():
    pending = new_codes()
    code = pending.issue(LAMP, T0)
    assert len(code) == 6
    assert code.isdigit()
    assert pending.redeem(code, T0 + timedelta(seconds=5)) == LAMP
    with pytest.raises(InvalidCode):
        pending.redeem(code, T0 + timedelta(seconds=6))


def test_redeem_expires_after_ttl():
    pending = new_codes()
    code = pending.issue(LAMP, T0)
    with pytest.raises(InvalidCode):
        pending.redeem(code, T0 + timedelta(seconds=121))
    # expired codes are gone, not merely refused once
    assert not pending.live(code, T0 + timedelta(seconds=1))


def test_redeem_at_ttl_boundary_still_valid():
    pending = new_codes()
    code = pending.issue(LAMP, T0)
    assert pending.redeem(code, T0 + timedelta(seconds=120)) == LAMP


def test_redeem_unknown_or_malformed_code():
    pending = new_codes()
    code = pending.issue(LAMP, T0)
    for bad in ("000000x", "", "abc"):
        with pytest.raises(InvalidCode):
            pending.redeem(bad, T0)
    # three wrong codes used up the pending code's attempts
    assert not pending.live(code, T0)


def test_at_most_five_pending_oldest_evicted():
    pending = new_codes()
    codes = [pending.issue(("light.turn_on", f"light.l{i}"), _gap(i)) for i in range(6)]
    assert len(set(codes)) == 6 and pending.evicted == 1
    later = _gap(6)
    assert not pending.live(codes[0], later)
    assert pending.redeem(codes[5], later) == ("light.turn_on", "light.l5")
    assert pending.redeem(codes[1], later) == ("light.turn_on", "light.l1")


def test_issue_purges_expired_before_counting():
    pending = new_codes()
    old = [pending.issue(("light.turn_on", f"light.l{i}"), _gap(i)) for i in range(5)]
    later = T0 + timedelta(seconds=500)
    fresh = pending.issue(("light.turn_on", "light.new"), later)
    assert pending.evicted == 0
    assert pending.redeem(fresh, later) == ("light.turn_on", "light.new")
    assert not any(pending.live(c, later) for c in old)


def test_sends_are_limited():
    pending = new_codes()
    pending.issue(LAMP, T0)
    with pytest.raises(Throttled):
        pending.issue(LAMP, T0 + timedelta(seconds=9))
    pending.issue(LAMP, T0 + timedelta(seconds=10))


def test_codes_use_secrets(monkeypatch):
    calls = []

    def fake_randbelow(n):
        calls.append(n)
        return 42

    monkeypatch.setattr("homelab.codes.secrets.randbelow", fake_randbelow)
    pending = new_codes()
    assert pending.issue(("light.turn_on", "light.a"), T0) == "000042"
    assert calls == [1_000_000]
