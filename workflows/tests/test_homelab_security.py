"""Security health, hardening plan and confirmed monitoring settings."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import llm_proxy
from app import create_app, init_profile
from homelab import findings, security, security_service, service, sources
from homelab.config import HomelabConfig
from homelab.models import (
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
                "flood_threshold": 50,
                "battery_low": 0,
                "census_max_age_hours": True,
            },
        },
    )
    assert out.kev_reviewed == {"CVE-2018-14847", "CVE-2023-30799"}
    assert out.ignore_entities == ("sensor.a", "sensor.b")
    assert out.flood_threshold == 50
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
    monkeypatch.setattr(llm_proxy, "PROXY_AUTH_TOKEN", TOKEN)
    security_service.reset()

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
    yield TestClient(app)
    security_service.reset()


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
        json={"kind": "threshold", "name": "flood_threshold", "value": 25},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is True and "code_sent" not in body
    assert body["plan"]["settings"]["after"]["thresholds"] == {"flood_threshold": 25}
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
    async def drifted(cfg, now, **kw):
        return _obs(census=_census(ports=(22, 53)))

    monkeypatch.setattr(sources, "observe", drifted)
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
    change = {
        "kind": "ignore_entity",
        "op": "add",
        "value": "sensor.dead",
        "dry_run": False,
    }
    api.post("/homelab/settings/propose", headers=AUTH, json=change)
    first = _code(telegram_sink[-1])
    api.post("/homelab/settings/propose", headers=AUTH, json=change)
    second = _code(telegram_sink[-1])
    assert (
        api.post(
            "/homelab/settings/confirm", headers=AUTH, json={"code": first}
        ).status_code
        == 200
    )
    r = api.post("/homelab/settings/confirm", headers=AUTH, json={"code": second})
    assert r.status_code == 409


def test_bad_codes_lock_confirmations(api, telegram_sink):
    for _ in range(3):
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
    # Even the real code waits out the lockout.
    assert r.status_code == 403 and "off for a few minutes" in r.text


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
