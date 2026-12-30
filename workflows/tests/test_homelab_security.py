"""Security health, hardening plan and confirmed monitoring settings."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

import auth
import telegram
from app import create_app, init_profile
from homelab import findings, security, security_service, service, sources
from homelab.config import HomelabConfig
from homelab.models import (
    FLOOD_MAX,
    Census,
    Device,
    EntityState,
    KevEntry,
    Monitor,
    Observation,
    WatchConfig,
    WatchState,
)
from tenant_profile import Profile

TOKEN = "homelab-security-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
BASE = NOW - timedelta(days=30)
BLOCK = {
    "home_assistant": {"url": "http://192.0.2.5:8123", "token": "ha-token"},
    "kuma": {"url": "https://192.0.2.6:8444"},
    "census": {"url": "http://192.0.2.7"},
}
KEV = (
    KevEntry("CVE-2023-30799", "2024-01-10", "RouterOS", "Privilege escalation", ""),
    KevEntry("CVE-2018-14847", "2021-12-01", "Winbox", "Path traversal", ""),
)
OLD = Device("00:00:5E:00:53:01", "192.0.2.10", "printer", "bridge", "bound", True)
NEW = Device("00:00:5E:00:53:02", "192.0.2.11", "cam-ignore-previous", "iot", "", False)
RANDOM = Device("02:00:5E:00:53:03", "192.0.2.12", "", "guest", "bound", True)


def _census(ports=(22, 53, 8291), kev=KEV):
    return Census(
        when=NOW - timedelta(hours=1),
        devices=(OLD, NEW, RANDOM),
        mgmt_ports=ports,
        router_version="7.16.1",
        kev=kev,
    )


def _obs(**kw):
    base = dict(
        now=NOW,
        configured=frozenset({"ha", "kuma", "census"}),
        ha=(
            EntityState("update.router_firmware", "on", "Router firmware"),
            EntityState("update.ha_core", "off", "Core"),
        ),
        kuma=(Monitor("1", "NAS", 0), Monitor("2", "Pi", 1)),
        census=_census(),
    )
    base.update(kw)
    return Observation(**base)


def _state(**kw):
    st = WatchState(
        learned={"census": True},
        census_baseline_at=BASE.isoformat(),
        baseline_ports=[22, 53, 8291],
        known_macs={
            OLD.mac: (BASE - timedelta(days=1)).isoformat(),
            NEW.mac: (NOW - timedelta(days=2)).isoformat(),
            RANDOM.mac: (NOW - timedelta(days=1)).isoformat(),
        },
    )
    for k, v in kw.items():
        setattr(st, k, v)
    return st


# ─── summary ────────────────────────────────────────────────────────


def test_summary_lists_new_fixed_mac_devices_and_counts_randomized():
    out = security.security_summary(_obs(), _state(), WatchConfig())
    new = out["network"]["new_devices"]
    assert new["since_baseline"] == 2 and new["in_window_randomized"] == 1
    assert [d["mac"] for d in new["in_window_universal"]] == [NEW.mac]
    assert out["network"]["not_in_dhcp_leases"] == 1
    assert out["network"]["no_hostname"] == 1


def test_summary_flags_kev_updates_and_monitors():
    out = security.security_summary(_obs(), _state(), WatchConfig())
    keys = {f["key"] for f in out["findings"]}
    assert {"kev:unreviewed", "updates:pending", "monitors:down", "devices:new"} <= keys
    assert out["overall"] == "attention"
    assert out["updates"]["items"] == [
        {"entity_id": "update.router_firmware", "name": "Router firmware"}
    ]
    assert out["monitors"]["down"] == ["NAS"]
    assert out["network"]["kev"]["entries"] == 2
    assert "not_collected" in out and "failed logins" in out["not_collected"]


def test_reviewed_kev_is_counted_not_listed():
    watch = WatchConfig(kev_reviewed=frozenset({"CVE-2023-30799", "CVE-2018-14847"}))
    out = security.security_summary(_obs(), _state(), watch)
    assert out["network"]["kev"]["reviewed"] == 2
    assert out["network"]["kev"]["to_check"] == []
    assert "kev:unreviewed" not in {f["key"] for f in out["findings"]}


def test_port_drift_and_plaintext_ports_warn():
    out = security.security_summary(
        _obs(census=_census(ports=(22, 23, 53))), _state(), WatchConfig()
    )
    ports = out["network"]["mgmt_ports"]
    assert ports["opened"] == [23] and ports["closed"] == [8291]
    levels = {f["key"]: f["level"] for f in out["findings"]}
    assert levels["ports:changed"] == "warn" and levels["port:23"] == "warn"
    assert levels["port:22"] == "info"


def test_an_outage_is_reported_not_read_as_clean():
    obs = _obs(census=None, errors={"census": "HTTP 503"})
    out = security.security_summary(obs, _state(), WatchConfig())
    assert out["sources"]["census"] == "outage"
    assert "network" not in out
    assert "census:outage" in {f["key"] for f in out["findings"]}


def test_hostnames_are_sanitized():
    evil = Device(
        "00:00:5E:00:53:09", "192.0.2.13", "x\n`[a](http://e)`" * 9, "i", "", True
    )
    cen = Census(when=NOW, devices=(evil,), mgmt_ports=(22,))
    state = _state(known_macs={evil.mac: NOW.isoformat()})
    out = security.security_summary(_obs(census=cen), state, WatchConfig())
    host = out["network"]["new_devices"]["in_window_universal"][0]["hostname"]
    assert "\n" not in host and host.endswith("…")


# ─── hardening plan ────────────────────────────────────────────────


def test_plan_steps_follow_the_findings_and_each_has_a_rollback():
    summary = security.security_summary(
        _obs(census=_census(ports=(22, 23, 53, 8291))), _state(), WatchConfig()
    )
    plan = security.hardening_plan(summary)
    ids = [s["id"] for s in plan["steps"]]
    assert ids[:4] == [
        "disable-plaintext-services",
        "limit-admin-services",
        "dns-not-open-resolver",
        "update-routeros",
    ]
    assert plan["applies_itself"] is False
    for step in plan["steps"]:
        assert step["commands"] and step["rollback"] and step["caution"]
    plain = plan["steps"][0]
    assert plain["commands"] == ["/ip service disable telnet"]
    assert plain["rollback"] == ["/ip service enable telnet"]


def test_plan_without_findings_keeps_only_the_general_step():
    summary = security.security_summary(
        _obs(census=_census(ports=(), kev=())), _state(baseline_ports=[]), WatchConfig()
    )
    assert [s["id"] for s in security.hardening_plan(summary)["steps"]] == [
        "mac-access-admin-only"
    ]


# ─── settings ───────────────────────────────────────────────────────


def test_overrides_only_add_and_stay_in_bounds():
    watch = WatchConfig(
        ignore_entities=("sensor.a",), kev_reviewed=frozenset({"CVE-2018-14847"})
    )
    out = security.apply_overrides(
        watch,
        {
            "kev_reviewed": ["cve-2023-30799", "junk"],
            "ignore_entities": ["sensor.a", "sensor.b", "light.*", "BAD"],
            "thresholds": {
                "flood_threshold": 15,
                "battery_low": 0,
                "census_max_age_hours": True,
            },
        },
    )
    assert out.kev_reviewed == {"CVE-2018-14847", "CVE-2023-30799"}
    assert out.ignore_entities == ("sensor.a", "sensor.b")
    assert out.flood_threshold == 15
    assert out.battery_low == watch.battery_low
    assert out.census_max_age_hours == watch.census_max_age_hours


@pytest.mark.parametrize(
    "raw",
    [
        {"kind": "nope"},
        {"kind": "kev_reviewed", "op": "add", "value": "not-a-cve"},
        {"kind": "ignore_entity", "op": "add", "value": "light.*"},
        {"kind": "ignore_entity", "op": "drop", "value": "light.a"},
        {"kind": "threshold", "name": "flood_threshold", "value": 1000},
        {"kind": "threshold", "name": "anything", "value": 5},
        {"kind": "threshold", "name": "flood_threshold", "value": "5"},
        {"kind": "threshold", "name": "source_down_after", "value": True},
    ],
)
def test_bad_changes_are_refused(raw):
    with pytest.raises(ValueError):
        security.validate_change(raw)


def test_profile_values_cannot_be_removed_here():
    watch = WatchConfig(kev_reviewed=frozenset({"CVE-2018-14847"}))
    change = security.validate_change(
        {"kind": "kev_reviewed", "op": "remove", "value": "CVE-2018-14847"}
    )
    with pytest.raises(ValueError, match="local_file"):
        security.plan_change(change, {}, watch, WatchState(), None, [])


def test_overrides_reach_the_watch(brain_db):
    cfg = HomelabConfig.from_block(BLOCK)
    brain_db.homelab_put("settings", {"ignore_entities": ["sensor.dead"]})
    eff = service.effective_config(brain_db, cfg)
    assert "sensor.dead" in eff.watch.ignore_entities
    assert findings.is_ignored("sensor.dead", eff.watch.ignore_entities)
    assert service.effective_config(None, cfg) is cfg


# ─── API: propose, confirm, rollback ────────────────────────────────


@pytest.fixture()
def api(brain_db, monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "PROXY_AUTH_TOKEN", TOKEN)

    async def fake_observe(cfg, now, **kw):
        return _obs()

    monkeypatch.setattr(sources, "observe", fake_observe)
    app = create_app(brain_db=brain_db)
    init_profile(
        app,
        brain_db,
        profile=Profile(name="t", raw={"homelab": BLOCK}),
        soul_path=str(tmp_path / "soul.md"),
    )
    brain_db.homelab_put("watch", _state().to_dict())
    # Most tests issue several codes in a row; the send limit has its own test.
    security_service._codes.min_interval = timedelta(0)
    security_service._codes.per_hour = 1000
    return TestClient(app)


@pytest.fixture()
def telegram_sink(monkeypatch):
    sent = []

    async def sink(text):
        sent.append(text)
        return True

    monkeypatch.setattr(security_service.telegram, "notify_private", sink)
    return sent


def _code(text):
    return text.split("within 5 minutes: ")[1].split("\n")[0]


def test_new_routes_need_the_bearer(api):
    for method, path in [
        ("GET", "/homelab/security"),
        ("GET", "/homelab/security/plan"),
        ("GET", "/homelab/settings"),
        ("POST", "/homelab/settings/propose"),
        ("POST", "/homelab/settings/confirm"),
    ]:
        assert api.request(method, path).status_code == 401, path


def test_security_route_returns_the_summary(api):
    body = api.get("/homelab/security", headers=AUTH).json()
    assert body["overall"] == "attention"
    assert body["network"]["router_version"] == "7.16.1"
    plan = api.get("/homelab/security/plan", headers=AUTH).json()
    assert plan["applies_itself"] is False and plan["steps"]


def test_dry_run_is_the_default_and_changes_nothing(api, telegram_sink):
    r = api.post(
        "/homelab/settings/propose",
        headers=AUTH,
        json={"kind": "threshold", "name": "flood_threshold", "value": 15},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is True and "code_sent" not in body
    assert body["plan"]["settings"]["after"]["thresholds"] == {"flood_threshold": 15}
    assert telegram_sink == []
    assert (
        api.get("/homelab/settings", headers=AUTH).json()["overrides"]["thresholds"]
        == {}
    )


def test_code_goes_to_telegram_only_and_confirm_applies(api, telegram_sink, brain_db):
    change = {"kind": "kev_reviewed", "op": "add", "value": "CVE-2023-30799"}
    body = api.post(
        "/homelab/settings/propose", headers=AUTH, json={**change, "dry_run": False}
    ).json()
    assert body["code_sent"] is True and len(telegram_sink) == 1
    code = _code(telegram_sink[0])
    assert code not in json.dumps(body)
    done = api.post("/homelab/settings/confirm", headers=AUTH, json={"code": code})
    assert done.status_code == 200, done.text
    view = api.get("/homelab/settings", headers=AUTH).json()
    assert view["overrides"]["kev_reviewed"] == ["CVE-2023-30799"]
    assert len(view["history"]) == 1
    # Single use.
    again = api.post("/homelab/settings/confirm", headers=AUTH, json={"code": code})
    assert again.status_code == 403
    summary = api.get("/homelab/security", headers=AUTH).json()
    assert summary["network"]["kev"]["reviewed"] == 1


def test_rollback_restores_the_previous_settings(api, telegram_sink):
    def apply(change):
        api.post(
            "/homelab/settings/propose", headers=AUTH, json={**change, "dry_run": False}
        )
        r = api.post(
            "/homelab/settings/confirm",
            headers=AUTH,
            json={"code": _code(telegram_sink[-1])},
        )
        assert r.status_code == 200, r.text

    apply({"kind": "ignore_entity", "op": "add", "value": "sensor.dead"})
    assert api.get("/homelab/settings", headers=AUTH).json()["overrides"][
        "ignore_entities"
    ] == ["sensor.dead"]
    apply({"kind": "rollback"})
    view = api.get("/homelab/settings", headers=AUTH).json()
    assert view["overrides"]["ignore_entities"] == [] and view["history"] == []


def test_accept_ports_rebaselines_and_rolls_back(
    api, telegram_sink, brain_db, monkeypatch
):
    async def drifted(cfg, **kw):
        return _census(ports=(22, 53))

    monkeypatch.setattr(sources, "fetch_census", drifted)
    api.post(
        "/homelab/settings/propose",
        headers=AUTH,
        json={"kind": "accept_ports", "dry_run": False},
    )
    r = api.post(
        "/homelab/settings/confirm",
        headers=AUTH,
        json={"code": _code(telegram_sink[-1])},
    )
    assert r.status_code == 200, r.text
    assert service.load_state(brain_db).baseline_ports == [22, 53]
    api.post(
        "/homelab/settings/propose",
        headers=AUTH,
        json={"kind": "rollback", "dry_run": False},
    )
    api.post(
        "/homelab/settings/confirm",
        headers=AUTH,
        json={"code": _code(telegram_sink[-1])},
    )
    assert service.load_state(brain_db).baseline_ports == [22, 53, 8291]


def test_a_stale_proposal_is_refused(api, telegram_sink):
    # Two threshold proposals both plan cleanly on their own: only the
    # summary re-check can tell the second one went stale.
    for value in (15, 18):
        api.post(
            "/homelab/settings/propose",
            headers=AUTH,
            json={
                "kind": "threshold",
                "name": "flood_threshold",
                "value": value,
                "dry_run": False,
            },
        )
    first, second = (_code(t) for t in telegram_sink)
    ok = api.post("/homelab/settings/confirm", headers=AUTH, json={"code": first})
    assert ok.status_code == 200
    r = api.post("/homelab/settings/confirm", headers=AUTH, json={"code": second})
    assert r.status_code == 409 and "Settings changed" in r.text


def test_wrong_codes_with_nothing_pending_lock_nobody_out(api, telegram_sink):
    for _ in range(5):
        r = api.post("/homelab/settings/confirm", headers=AUTH, json={"code": "000000"})
        assert r.status_code == 403
    api.post(
        "/homelab/settings/propose",
        headers=AUTH,
        json={
            "kind": "threshold",
            "name": "battery_low",
            "value": 30,
            "dry_run": False,
        },
    )
    r = api.post(
        "/homelab/settings/confirm",
        headers=AUTH,
        json={"code": _code(telegram_sink[-1])},
    )
    assert r.status_code == 200, r.text


def test_three_wrong_codes_cancel_the_pending_change(api, telegram_sink):
    api.post(
        "/homelab/settings/propose",
        headers=AUTH,
        json={
            "kind": "threshold",
            "name": "battery_low",
            "value": 30,
            "dry_run": False,
        },
    )
    code = _code(telegram_sink[-1])
    wrong = "000000" if code != "000000" else "111111"
    texts = [
        api.post("/homelab/settings/confirm", headers=AUTH, json={"code": wrong}).text
        for _ in range(3)
    ]
    assert "cancelled" in texts[-1] and "cancelled" not in texts[0]
    r = api.post("/homelab/settings/confirm", headers=AUTH, json={"code": code})
    assert r.status_code == 403


def test_bad_change_is_400(api):
    r = api.post(
        "/homelab/settings/propose",
        headers=AUTH,
        json={"kind": "ignore_entity", "op": "add", "value": "light.*"},
    )
    assert r.status_code == 400


def test_unsent_code_changes_nothing(api, monkeypatch):
    async def down(text):
        return False

    monkeypatch.setattr(security_service.telegram, "notify_private", down)
    body = api.post(
        "/homelab/settings/propose",
        headers=AUTH,
        json={
            "kind": "threshold",
            "name": "battery_low",
            "value": 30,
            "dry_run": False,
        },
    ).json()
    assert body["code_sent"] is False


# ─── confirmation codes ─────────────────────────────────────────────

from homelab import codes as codes_mod  # noqa: E402


def _store(**kw):
    base = dict(ttl=timedelta(minutes=5), min_interval=timedelta(0), per_hour=100)
    base.update(kw)
    return codes_mod.ConfirmationCodes(**base)


def test_a_clock_that_steps_back_does_not_block_new_codes():
    """WSL can set the clock back; the wait must not grow by as much."""
    store = _store(min_interval=timedelta(seconds=30))
    store.issue("first", NOW)
    back = NOW - timedelta(hours=2)
    with pytest.raises(codes_mod.Throttled):
        store.issue("too soon", back)
    store.issue("second", back + timedelta(seconds=30))


def test_expired_code_is_refused():
    store = _store()
    code = store.issue("p", NOW)
    with pytest.raises(codes_mod.InvalidCode):
        store.redeem(code, NOW + timedelta(minutes=6))


def test_code_is_single_use():
    store = _store()
    code = store.issue("p", NOW)
    assert store.redeem(code, NOW) == "p"
    with pytest.raises(codes_mod.InvalidCode):
        store.redeem(code, NOW)


def test_a_used_code_sent_again_is_no_guess_at_another():
    """A client retrying after a lost reply must not cancel other changes."""
    store = _store(attempts=3)
    first, second = store.issue("a", NOW), store.issue("b", NOW)
    assert store.redeem(first, NOW) == "a"
    for _ in range(5):
        with pytest.raises(codes_mod.InvalidCode, match="already used"):
            store.redeem(first, NOW + timedelta(minutes=1))
    assert store.redeem(second, NOW) == "b"


def test_a_code_that_never_reached_the_owner_counts_as_a_guess():
    store = _store(attempts=1)
    lost, _ = store.issue("a", NOW), store.issue("b", NOW)
    store.discard(lost)
    with pytest.raises(codes_mod.InvalidCode, match="cancelled"):
        store.redeem(lost, NOW)


def test_oldest_code_is_evicted_past_max_pending():
    store = _store(max_pending=5)
    issued = [store.issue(i, NOW) for i in range(6)]
    assert len(store) == 5
    with pytest.raises(codes_mod.InvalidCode):
        store.redeem(issued[0], NOW)
    assert store.redeem(issued[5], NOW) == 5


def test_misses_below_the_limit_keep_the_code_alive():
    store = _store(attempts=3)
    code = store.issue("p", NOW)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(2):
        with pytest.raises(codes_mod.InvalidCode, match="Invalid or expired"):
            store.redeem(wrong, NOW)
    assert store.redeem(code, NOW) == "p"


def test_misses_count_per_proposal_not_globally():
    store = _store(attempts=3)
    first = store.issue("a", NOW)
    wrong = next(c for c in ("000000", "111111", "222222") if c != first)
    for _ in range(2):
        with pytest.raises(codes_mod.InvalidCode):
            store.redeem(wrong, NOW)
    second = store.issue("b", NOW)
    with pytest.raises(codes_mod.InvalidCode, match="cancelled"):
        store.redeem(
            next(c for c in ("333333", "444444") if c not in (first, second)), NOW
        )
    # The first took three misses and is gone; the second took one.
    with pytest.raises(codes_mod.InvalidCode):
        store.redeem(first, NOW)
    assert store.redeem(second, NOW) == "b"


def test_send_limit_spacing_and_hourly_cap():
    store = _store(min_interval=timedelta(seconds=30), per_hour=2)
    store.issue("a", NOW)
    with pytest.raises(codes_mod.Throttled, match="wait"):
        store.issue("b", NOW + timedelta(seconds=10))
    store.issue("b", NOW + timedelta(seconds=31))
    with pytest.raises(codes_mod.Throttled, match="last hour"):
        store.issue("c", NOW + timedelta(minutes=5))
    assert len(store) == 2
    store.issue("c", NOW + timedelta(minutes=61))


def test_discarded_code_leaves_nothing_pending():
    store = _store()
    code = store.issue("p", NOW)
    store.discard(code)
    assert len(store) == 0


# ─── service ────────────────────────────────────────────────────────


def test_propose_is_a_dry_run_by_default():
    import inspect

    params = inspect.signature(security_service.propose).parameters
    assert params["dry_run"].default is True


@pytest.mark.asyncio
async def test_code_stays_off_the_alert_log(brain_db, monkeypatch):
    import telegram

    sent = []

    async def fake_send(text):
        sent.append(text)
        return True

    monkeypatch.setattr(telegram, "_send", fake_send)
    recorded = []
    monkeypatch.setattr(telegram, "_alert_sink", lambda *a: recorded.append(a))
    await telegram.notify("sanity: an ordinary send is recorded")
    assert len(recorded) == 1
    cfg = HomelabConfig.from_block(BLOCK)
    out = await security_service.propose(
        brain_db,
        cfg,
        {"kind": "threshold", "name": "battery_low", "value": 30},
        dry_run=False,
        notify=telegram.notify,
    )
    assert out["code_sent"] is True and len(sent) == 2
    assert len(recorded) == 1  # the code went out unrecorded


@pytest.mark.asyncio
async def test_failed_send_leaves_no_code(brain_db):
    async def down(text):
        return False

    out = await security_service.propose(
        brain_db,
        HomelabConfig.from_block(BLOCK),
        {"kind": "threshold", "name": "battery_low", "value": 30},
        dry_run=False,
        notify=down,
    )
    assert out["code_sent"] is False and len(security_service._codes) == 0


@pytest.mark.asyncio
async def test_confirm_holds_the_watch_lock(brain_db, monkeypatch):
    sent = []

    async def sink(text):
        sent.append(text)
        return True

    cfg = HomelabConfig.from_block(BLOCK)
    await security_service.propose(
        brain_db,
        cfg,
        {"kind": "threshold", "name": "battery_low", "value": 30},
        dry_run=False,
        notify=sink,
    )
    real = security.plan_change
    held = []

    def spy(*a, **kw):
        held.append(service._watch_lock.locked())
        return real(*a, **kw)

    monkeypatch.setattr(security, "plan_change", spy)
    await security_service.confirm(brain_db, cfg, _code(sent[0]))
    assert held == [True]


@pytest.mark.asyncio
async def test_history_keeps_the_last_ten(brain_db):
    security_service._codes.min_interval = timedelta(0)
    security_service._codes.per_hour = 1000
    sent = []

    async def sink(text):
        sent.append(text)
        return True

    cfg = HomelabConfig.from_block(BLOCK)
    for value in range(21, 32):
        await security_service.propose(
            brain_db,
            cfg,
            {"kind": "threshold", "name": "battery_low", "value": value},
            dry_run=False,
            notify=sink,
        )
        await security_service.confirm(brain_db, cfg, _code(sent[-1]))
    assert len(security_service.load_history(brain_db)) == security.HISTORY_CAP


def test_accept_ports_clears_the_alerted_mark(
    api, telegram_sink, brain_db, monkeypatch
):
    brain_db.homelab_put("watch", _state(alerted_ports=[22, 53]).to_dict())

    async def census(cfg, **kw):
        return _census(ports=(22, 53))

    monkeypatch.setattr(sources, "fetch_census", census)
    api.post(
        "/homelab/settings/propose",
        headers=AUTH,
        json={"kind": "accept_ports", "dry_run": False},
    )
    api.post(
        "/homelab/settings/confirm",
        headers=AUTH,
        json={"code": _code(telegram_sink[-1])},
    )
    state = service.load_state(brain_db)
    assert state.baseline_ports == [22, 53] and state.alerted_ports is None


def test_route_refuses_a_json_true_value(api):
    r = api.post(
        "/homelab/settings/propose",
        headers=AUTH,
        json={"kind": "threshold", "name": "source_down_after", "value": True},
    )
    assert r.status_code == 422


def test_route_throttles_codes(api, telegram_sink, monkeypatch):
    # the real send limit, which the api fixture lifts
    monkeypatch.setattr(security_service, "_codes", security_service._new_codes())
    body = {"kind": "threshold", "name": "battery_low", "value": 30, "dry_run": False}
    assert (
        api.post("/homelab/settings/propose", headers=AUTH, json=body).status_code
        == 200
    )
    r = api.post("/homelab/settings/propose", headers=AUTH, json=body)
    assert r.status_code == 429 and len(telegram_sink) == 1


# ─── validation ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "ok"), [(1, False), (2, True), (19, True), (20, False)]
)
def test_threshold_bounds(value, ok):
    raw = {"kind": "threshold", "name": "flood_threshold", "value": value}
    if ok:
        assert security.validate_change(raw)["value"] == value
    else:
        with pytest.raises(ValueError):
            security.validate_change(raw)


def test_a_burst_below_the_flood_threshold_fits_the_outbox():
    assert FLOOD_MAX < service.OUTBOX_CAP
    block = {"home_assistant": {"flood_threshold": 30}}
    assert HomelabConfig.from_block(block).watch.flood_threshold == FLOOD_MAX


def test_bool_value_is_refused():
    with pytest.raises(ValueError):
        security.validate_change(
            {"kind": "threshold", "name": "battery_low", "value": True}
        )


@pytest.mark.parametrize(
    "raw",
    [
        {"kind": "kev_reviewed", "op": "add", "value": "CVE-2023-1"},
        {"kind": "kev_reviewed", "op": "add", "value": "CVE-2023-30799x"},
        {"kind": "kev_reviewed", "op": "add", "value": "CVE-2023-123456789"},
        {"kind": "ignore_entity", "op": "add", "value": "Sensor.Garage"},
        {"kind": "ignore_entity", "op": "add", "value": "sensor." + "a" * 300},
    ],
)
def test_malformed_ids_are_refused(raw):
    with pytest.raises(ValueError):
        security.validate_change(raw)


def test_cve_is_normalized_to_upper_case():
    out = security.validate_change(
        {"kind": "kev_reviewed", "op": "add", "value": "cve-2023-30799"}
    )
    assert out["value"] == "CVE-2023-30799"


def test_clean_settings_keeps_only_known_keys():
    assert set(security.clean_settings({"x": 1})) == {
        "kev_reviewed",
        "ignore_entities",
        "thresholds",
    }


def test_adding_a_kev_the_profile_already_reviewed_is_refused():
    watch = WatchConfig(kev_reviewed=frozenset({"CVE-2023-30799"}))
    change = security.validate_change(
        {"kind": "kev_reviewed", "op": "add", "value": "CVE-2023-30799"}
    )
    with pytest.raises(ValueError, match="already marked"):
        security.plan_change(change, {}, watch, WatchState(), None, [])


def test_override_lists_are_capped():
    full = {"ignore_entities": [f"sensor.s{i}" for i in range(security.OVERRIDE_CAP)]}
    change = security.validate_change(
        {"kind": "ignore_entity", "op": "add", "value": "sensor.one_more"}
    )
    with pytest.raises(ValueError, match="at most"):
        security.plan_change(change, full, WatchConfig(), WatchState(), None, [])


@pytest.mark.parametrize(
    ("name", "value", "ok"),
    [
        ("census_max_age_hours", 168, False),  # profile 13: looser
        ("census_max_age_hours", 6, True),
        ("unavailable_after_minutes", 1440, False),
        ("source_down_after", 20, False),
        ("source_down_after", 1, True),
        ("battery_low", 10, False),  # profile 20: looser
        ("battery_low", 40, True),
        ("flood_threshold", 15, True),  # grouping only: either way
        ("flood_threshold", 3, True),
    ],
)
def test_thresholds_only_move_stricter_than_the_profile(name, value, ok):
    change = security.validate_change(
        {"kind": "threshold", "name": name, "value": value}
    )
    if ok:
        security.plan_change(change, {}, WatchConfig(), WatchState(), None, [])
    else:
        with pytest.raises(ValueError, match="stricter"):
            security.plan_change(change, {}, WatchConfig(), WatchState(), None, [])


def test_a_hand_edited_loose_threshold_is_not_applied():
    out = security.apply_overrides(
        WatchConfig(), {"thresholds": {"census_max_age_hours": 168}}
    )
    assert out.census_max_age_hours == WatchConfig().census_max_age_hours


def test_threshold_summary_reads_the_override_as_from():
    change = security.validate_change(
        {"kind": "threshold", "name": "battery_low", "value": 40}
    )
    plan = security.plan_change(
        change,
        {"thresholds": {"battery_low": 30}},
        WatchConfig(),
        WatchState(),
        None,
        [],
    )
    assert plan["summary"] == "Set battery_low from 30 to 40."


def test_rollback_summary_is_flattened_and_capped():
    history = [{"summary": "x\n" * 300, "settings": {}}]
    plan = security.plan_change(
        {"kind": "rollback"}, {}, WatchConfig(), WatchState(), None, history
    )
    assert "\n" not in plan["summary"] and len(plan["summary"]) < 200


def test_rollback_to_no_baseline_says_the_watch_relearns():
    history = [{"summary": "accept", "settings": {}, "baseline_ports": None}]
    plan = security.plan_change(
        {"kind": "rollback"}, {}, WatchConfig(), _state(), None, history
    )
    assert "learns the ports it sees next" in plan["summary"]


# ─── summary edges ──────────────────────────────────────────────────


def test_only_the_census_down_reads_attention():
    obs = _obs(
        census=None, errors={"census": "HTTP 503"}, kuma=(Monitor("2", "Pi", 1),)
    )
    out = security.security_summary(obs, _state(), WatchConfig())
    assert out["overall"] == "attention"


def test_nothing_configured_is_unknown():
    obs = Observation(now=NOW, configured=frozenset())
    assert (
        security.security_summary(obs, _state(), WatchConfig())["overall"] == "unknown"
    )


def test_without_a_census_the_verdict_is_partial():
    obs = Observation(
        now=NOW, configured=frozenset({"kuma"}), kuma=(Monitor("2", "Pi", 1),)
    )
    assert (
        security.security_summary(obs, _state(), WatchConfig())["overall"] == "partial"
    )


def test_unreadable_census_parts_warn():
    cen = Census(when=NOW, devices=(OLD,), mgmt_ports=None, kev=None)
    obs = _obs(
        census=cen,
        kuma=(Monitor("2", "Pi", 1),),
        errors={"census.ports": "HTTP 500", "census.kev": "bad json"},
    )
    out = security.security_summary(obs, _state(), WatchConfig())
    keys = {f["key"]: f["level"] for f in out["findings"]}
    assert keys["census:part:ports"] == "warn" and keys["census:part:kev"] == "warn"
    assert out["overall"] == "attention"


def test_kev_alone_is_info_not_attention():
    obs = _obs(kuma=(Monitor("2", "Pi", 1),), census=_census(ports=(22, 53, 8291)))
    out = security.security_summary(obs, _state(), WatchConfig())
    levels = {f["key"]: f["level"] for f in out["findings"]}
    assert levels["kev:unreviewed"] == "info"
    assert out["overall"] == "ok"


def test_an_unknown_open_port_is_reported():
    out = security.security_summary(
        _obs(census=_census(ports=(22, 53, 8080, 8291))),
        _state(baseline_ports=[22, 53, 8080, 8291]),
        WatchConfig(),
    )
    finding = next(f for f in out["findings"] if f["key"] == "port:8080")
    assert (
        finding["level"] == "info" and "not a known RouterOS service" in finding["text"]
    )


def test_a_junk_known_mac_key_does_not_crash():
    state = _state()
    state.known_macs["zz:00:00:00:00:01"] = NOW.isoformat()
    state.known_macs[""] = NOW.isoformat()
    security.security_summary(_obs(), state, WatchConfig())


def test_empty_port_baseline_still_compares():
    out = security.security_summary(
        _obs(census=_census(ports=(22,))), _state(baseline_ports=[]), WatchConfig()
    )
    assert "ports:changed" in {f["key"] for f in out["findings"]}
    assert out["network"]["mgmt_ports"]["opened"] == [22]


def test_census_stale_past_the_limit():
    cen = Census(
        when=NOW - timedelta(hours=30), devices=(OLD,), mgmt_ports=(22, 53, 8291)
    )
    out = security.security_summary(
        _obs(census=cen), _state(), WatchConfig(census_max_age_hours=24)
    )
    assert "census:stale" in {f["key"] for f in out["findings"]}


def test_device_first_seen_at_the_baseline_is_not_new():
    state = _state(known_macs={NEW.mac: BASE.isoformat()})
    out = security.security_summary(_obs(), state, WatchConfig())
    assert out["network"]["new_devices"]["since_baseline"] == 0


def test_plan_opens_with_safe_mode_and_names_the_vpn_path():
    summary = security.security_summary(
        _obs(census=_census(ports=(22, 8291))), _state(), WatchConfig()
    )
    plan = security.hardening_plan(summary)
    assert plan["how"].startswith("Turn on Safe Mode first")
    limit = next(s for s in plan["steps"] if s["id"] == "limit-admin-services")
    assert "100.64.0.0/10" in limit["example"]
    mac = next(s for s in plan["steps"] if s["id"] == "mac-access-admin-only")
    assert "list=LAN" in mac["check_first"]
    for step in plan["steps"]:
        assert "Safe Mode" in step["caution"] or step["id"] == "update-routeros"


def test_every_step_in_safe_mode_says_how_to_keep_the_change():
    """RouterOS undoes everything when a session ends inside Safe Mode."""
    obs = _obs(census=replace(_obs().census, mgmt_ports=(22, 23, 53)))
    summary = security.security_summary(obs, _state(), WatchConfig())
    plan = security.hardening_plan(summary)
    assert "Ctrl+X again" in plan["how"] and "100 changes" in plan["how"]
    steps = {s["id"]: s for s in plan["steps"]}
    assert len(steps) == 5
    update = steps.pop("update-routeros")
    assert "finish" not in update
    # It reboots, which would undo every step still inside Safe Mode.
    assert update["caution"].startswith("Release Safe Mode before this step")
    for step in steps.values():
        assert "Turn on Safe Mode first" in step["caution"]
        finish = step["finish"]
        assert finish.index("second session") < finish.index("Ctrl+X again")
        assert "undoes" in finish


def test_a_census_dated_ahead_asks_for_the_scanner_clock():
    obs = _obs()
    late = replace(obs, errors={**obs.errors, "census.clock": "dated 10h ahead"})
    out = security.security_summary(late, _state(), WatchConfig())
    (found,) = [f for f in out["findings"] if f["key"] == "census:part:clock"]
    assert found["level"] == "warn" and "clock" in found["text"]
    assert "could not be read" not in found["text"]


def test_update_rollback_is_a_command():
    summary = security.security_summary(_obs(), _state(), WatchConfig())
    step = next(
        s
        for s in security.hardening_plan(summary)["steps"]
        if s["id"] == "update-routeros"
    )
    assert step["rollback"] == ["/system package downgrade"]
    assert "/system routerboard upgrade" in step["commands"]


# ─── effective_config call sites ────────────────────────────────────


@pytest.mark.asyncio
async def test_run_watch_honours_an_ignored_entity_override(brain_db, monkeypatch):
    cfg = HomelabConfig.from_block({"home_assistant": BLOCK["home_assistant"]})
    down_since = (NOW - timedelta(hours=2)).isoformat()
    state = WatchState(
        learned={"ha": True}, ha_unavailable_since={"sensor.dead": down_since}
    )
    brain_db.homelab_put("watch", state.to_dict())

    async def observe(c, now, **kw):
        return Observation(
            now=NOW,
            configured=frozenset({"ha"}),
            ha=(EntityState("sensor.dead", "unavailable", "Dead"),),
        )

    monkeypatch.setattr(sources, "observe", observe)
    sent = []

    async def sink(text):
        sent.append(text)
        return True

    brain_db.homelab_put("settings", {"ignore_entities": ["sensor.dead"]})
    out = await service.run_watch(brain_db, cfg, now=NOW, notify=sink)
    assert out["alerts"] == 0 and sent == []
    # Without the override the same state alerts.
    brain_db.homelab_put_many({"settings": {}, "watch": state.to_dict()})
    out = await service.run_watch(brain_db, cfg, now=NOW, notify=sink)
    assert out["alerts"] == 1


def test_health_uses_the_override_census_limit(brain_db):
    cfg = HomelabConfig.from_block({"census": BLOCK["census"]})
    brain_db.homelab_put(
        "health",
        {
            "sources": {"census": {"ok": True, "last_success": NOW.isoformat()}},
            "last_run": NOW.isoformat(),
            "census_when": (NOW - timedelta(hours=5)).isoformat(),
        },
    )
    assert (
        "census_stale"
        not in service.health(brain_db, cfg, detail=True, now=NOW)["problems"]
    )
    brain_db.homelab_put("settings", {"thresholds": {"census_max_age_hours": 2}})
    assert (
        "census_stale"
        in service.health(brain_db, cfg, detail=True, now=NOW)["problems"]
    )


@pytest.mark.asyncio
async def test_home_reply_leaves_out_an_override_ignored_entity(brain_db, monkeypatch):
    import chat_commands

    async def observe(c, now, **kw):
        return Observation(
            now=NOW,
            configured=frozenset({"ha"}),
            ha=(EntityState("sensor.dead", "unavailable", "Dead Sensor"),),
        )

    monkeypatch.setattr(sources, "observe", observe)
    profile = Profile(
        name="t", raw={"homelab": {"home_assistant": BLOCK["home_assistant"]}}
    )
    before = await chat_commands._handle_home_command(
        ("home", ""), brain_db=brain_db, profile=profile
    )
    assert "Dead Sensor" in before
    brain_db.homelab_put("settings", {"ignore_entities": ["sensor.dead"]})
    after = await chat_commands._handle_home_command(
        ("home", ""), brain_db=brain_db, profile=profile
    )
    assert "Dead Sensor" not in after


@pytest.mark.asyncio
async def test_report_uses_the_override(brain_db, monkeypatch):
    import telegram
    from generators import common, homelab_jobs
    from homelab import report

    monkeypatch.setattr(
        homelab_jobs, "_homelab_config", lambda name: HomelabConfig.from_block(BLOCK)
    )

    async def observe(c, now, **kw):
        return _obs()

    monkeypatch.setattr(sources, "observe", observe)
    seen = []
    monkeypatch.setattr(
        report, "render_report", lambda obs, st, watch: seen.append(watch) or "r"
    )

    async def notify_long(text):
        return 1, 1

    monkeypatch.setattr(telegram, "notify_long", notify_long)
    monkeypatch.setattr(common, "_record_status", lambda *a, **k: None)
    brain_db.homelab_put("settings", {"ignore_entities": ["sensor.dead"]})
    await homelab_jobs.homelab_report_generator(brain_db)
    assert "sensor.dead" in seen[0].ignore_entities


# ─── one observation per check-in, plain text for Claude ────────────


@pytest.mark.asyncio
async def test_status_then_plan_reuse_one_observation(monkeypatch, brain_db):
    calls = []

    async def observe(c, now, **kw):
        calls.append(now)
        return replace(_obs(census=_census(ports=(22,))), now=now)

    monkeypatch.setattr(sources, "observe", observe)
    cfg = HomelabConfig.from_block(BLOCK)
    await security_service.status(brain_db, cfg, new_days=7, now=NOW)
    # each request builds its own config, so equal must be enough to reuse
    again = HomelabConfig.from_block(BLOCK)
    assert again is not cfg
    await security_service.plan(brain_db, again, now=NOW + timedelta(seconds=30))
    assert len(calls) == 1
    await security_service.status(
        brain_db, cfg, new_days=7, now=NOW + security_service.OBS_REUSE
    )
    assert len(calls) == 2


def test_summary_text_for_claude_is_not_markdown_escaped():
    dev = Device("00:00:5E:00:53:0A", "192.0.2.14", "nas_box*1", "bridge_lan", "", True)
    cen = Census(when=NOW, devices=(dev,), mgmt_ports=(22,))
    state = _state(known_macs={dev.mac: NOW.isoformat()})
    out = security.security_summary(_obs(census=cen), state, WatchConfig())
    row = out["network"]["new_devices"]["in_window_universal"][0]
    assert row["hostname"] == "nas_box*1" and row["interface"] == "bridge_lan"


# ─── a cancelled settings change is announced on Telegram, as HA's is ──


class _Notes:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    async def __call__(self, text):
        self.sent.append(text)
        return self.ok


async def _real_proposal(brain_db, cfg, at=NOW):
    sink = _Notes()
    await security_service.propose(
        brain_db,
        cfg,
        {"kind": "threshold", "op": "set", "name": "source_down_after", "value": 2},
        dry_run=False,
        now=at,
        notify=sink,
    )
    return sink.sent[0].split("this code within 5 minutes: ")[1].split("\n")[0]


@pytest.mark.asyncio
async def test_cancelled_settings_change_is_announced(brain_db):
    brain_db.homelab_put("watch", _state().to_dict())
    cfg = HomelabConfig.from_block(BLOCK)
    code = await _real_proposal(brain_db, cfg)
    wrong = "000000" if code != "000000" else "111111"
    notes = _Notes()
    for i in range(2):
        with pytest.raises(security_service.InvalidCode) as exc:
            await security_service.confirm(brain_db, cfg, wrong, now=NOW, notify=notes)
        assert "cancelled" not in str(exc.value)
    assert notes.sent == []
    with pytest.raises(security_service.InvalidCode) as exc:
        await security_service.confirm(brain_db, cfg, wrong, now=NOW, notify=notes)
    assert "cancelled" in str(exc.value)
    assert len(notes.sent) == 1 and "cancelled" in notes.sent[0]
    assert code not in notes.sent[0]
    with pytest.raises(security_service.InvalidCode):
        await security_service.confirm(brain_db, cfg, code, now=NOW, notify=notes)
    assert security_service.load_settings(brain_db)["thresholds"] == {}


@pytest.mark.asyncio
async def test_failed_settings_cancellation_notice_is_logged(brain_db, caplog):
    brain_db.homelab_put("watch", _state().to_dict())
    cfg = HomelabConfig.from_block(BLOCK)
    await _real_proposal(brain_db, cfg)
    with caplog.at_level("WARNING", logger="clawrange.homelab"):
        for i in range(3):
            with pytest.raises(security_service.InvalidCode):
                await security_service.confirm(
                    brain_db, cfg, f"99999{i}", now=NOW, notify=_Notes(ok=False)
                )
    assert "cancellation notice" in caplog.text


def test_the_cancellation_notice_is_logged_as_homelab(api, telegram_sink, monkeypatch):
    """It was recorded as "other", so asking Claude for homelab alerts missed
    it. A cancelled /home action already carries "homelab"."""
    rows = []

    async def delivered(*args, **kwargs):
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(telegram, "BOT_TOKEN", "123:ABC")
    monkeypatch.setattr(telegram, "CHAT_ID", "1")
    monkeypatch.setattr(telegram, "_call", delivered)
    monkeypatch.setattr(telegram, "_alert_sink", lambda *row: rows.append(row))
    change = {"kind": "threshold", "name": "battery_low", "value": 30}
    api.post(
        "/homelab/settings/propose", headers=AUTH, json={**change, "dry_run": False}
    )
    code = _code(telegram_sink[-1])
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(3):
        api.post("/homelab/settings/confirm", headers=AUTH, json={"code": wrong})
    [(source, text, sent)] = rows
    assert (source, sent) == ("homelab", True)
    assert "cancelled" in text and code not in text


@pytest.mark.asyncio
async def test_the_notice_counts_every_cancelled_change(brain_db):
    """A wrong code counts against every pending change, so three can cancel
    several at once; the notice used to say one."""
    brain_db.homelab_put("watch", _state().to_dict())
    cfg = HomelabConfig.from_block(BLOCK)
    codes = [
        await _real_proposal(brain_db, cfg, at=NOW + timedelta(seconds=31 * i))
        for i in range(2)
    ]
    wrong = next(c for c in ("000000", "111111", "222222") if c not in codes)
    notes = _Notes()
    for _ in range(3):
        with pytest.raises(security_service.InvalidCode):
            await security_service.confirm(
                brain_db, cfg, wrong, now=NOW + timedelta(seconds=60), notify=notes
            )
    [notice] = notes.sent
    assert "2 pending monitoring changes" in notice and "were cancelled" in notice


@pytest.mark.parametrize(
    ("dropped", "text"),
    [
        (1, "a pending change took 4 wrong codes and was cancelled"),
        (3, "3 pending changes took 4 wrong codes and were cancelled"),
    ],
)
def test_cancelled_says_how_many_and_the_real_limit(dropped, text):
    exc = codes_mod.Cancelled(dropped, attempts=4)
    assert exc.sentence("change") == text


# ─── counts are not the display cap; approval text is literal ───────


def test_counts_are_not_cut_with_the_lists():
    state = _state()
    for n in range(40):
        state.known_macs[f"00:00:5E:00:60:{n:02X}"] = NOW.isoformat()
    kev = tuple(
        KevEntry(f"CVE-2001-{n:04d}", "2024-01-02", "RouterOS", "x", "x")
        for n in range(30)
    )
    out = security.security_summary(
        _obs(census=replace(_obs().census, kev=kev)), state, WatchConfig()
    )
    new = out["network"]["new_devices"]
    said = {f["key"]: f["text"] for f in out["findings"]}
    total = new["in_window"] - new["in_window_randomized"]
    assert total >= 40 and len(new["in_window_universal"]) == security.DEVICE_CAP
    assert said["devices:new"].startswith(f"{total} new device(s)")
    step = next(
        s for s in security.hardening_plan(out)["steps"] if s["id"] == "update-routeros"
    )
    assert step["why"].startswith("30 MikroTik KEV entries")


def test_a_partly_read_port_scan_is_not_called_a_closed_port():
    obs = _obs(census=replace(_obs().census, mgmt_ports=(22,)))
    state = replace(_state(), baseline_ports=[22, 8291])
    part = {**obs.errors, "census.ports": "1 malformed open entries skipped"}
    out = security.security_summary(replace(obs, errors=part), state, WatchConfig())
    assert out["network"]["mgmt_ports"]["closed"] == []
    keys = {f["key"] for f in out["findings"]}
    assert "ports:changed" not in keys and "census:part:ports" in keys


@pytest.mark.asyncio
async def test_the_approval_message_shows_the_id_it_applies_to(brain_db):
    """Unescaped, Telegram reads the underscores as italics and drops them."""
    sent = []

    async def sink(text):
        sent.append(text)
        return True

    entity = "binary_sensor.front_door_tamper_x"
    change = {"kind": "ignore_entity", "op": "add", "value": entity}
    cfg = HomelabConfig.from_block({})
    out = await security_service.propose(
        brain_db, cfg, change, dry_run=False, now=NOW, notify=sink
    )
    escaped = entity.replace("_", "\\_")
    assert f"Ignore {escaped}:" in sent[0]
    assert sent[0].startswith("\\[homelab] ")
    # The API reply is not Markdown.
    assert f"Ignore {entity}:" in out["plan"]["summary"]
    code = re.search(r"\b\d{6}\b", sent[0]).group()
    await security_service.confirm(brain_db, cfg, code, now=NOW, notify=sink)

    # A rollback quotes the earlier summary: escaped once, not twice.
    later = NOW + timedelta(minutes=5)
    out = await security_service.propose(
        brain_db, cfg, {"kind": "rollback"}, dry_run=False, now=later, notify=sink
    )
    assert f"Roll back: Ignore {escaped}:" in sent[1]
    assert f"Roll back: Ignore {entity}:" in out["plan"]["summary"]
