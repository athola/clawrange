"""/homelab/* and /healthz/homelab, plus the homelab generators."""

import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

import auth
import generators
import llm_proxy
import telegram
import tenant_profile
from app import create_app, init_profile
from homelab import service, sources
from homelab.models import (
    Census,
    Device,
    EntityState,
    Monitor,
    Observation,
    WatchConfig,
)
from homelab.report import render_home
from tenant_profile import Profile

TOKEN = "homelab-api-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
HA_TOKEN = "ha-secret-token"

BLOCK = {
    "home_assistant": {"url": "http://192.0.2.5:8123", "token": HA_TOKEN},
    "census": {"url": "http://192.0.2.7"},
}
CENSUS = Census(
    when=NOW,
    devices=(Device("00:00:5E:00:53:01", "192.0.2.10", "printer", "br", "ok", True),),
)


@pytest.fixture()
def api(brain_db, monkeypatch, tmp_path):
    monkeypatch.setattr(llm_proxy, "PROXY_AUTH_TOKEN", TOKEN)
    service.reset_actions()
    app = create_app(brain_db=brain_db)
    # the real bearer check, not conftest's bypass
    init_profile(
        app,
        brain_db,
        profile=Profile(name="t", raw={"homelab": BLOCK}),
        soul_path=str(tmp_path / "soul.md"),
    )
    yield TestClient(app)
    service.reset_actions()


@pytest.fixture()
def failing_ha(monkeypatch):
    async def fake(cfg, now, **kw):
        return Observation(
            now=NOW,
            configured=frozenset({"ha", "census"}),
            census=CENSUS,
            errors={"ha": "HTTP 401"},
        )

    monkeypatch.setattr(sources, "observe", fake)


def test_routes_absent_without_homelab_block(brain_db, tmp_path):
    app = create_app(brain_db=brain_db)
    init_profile(
        app,
        brain_db,
        profile=Profile(name="t", raw={}),
        soul_path=str(tmp_path / "soul.md"),
    )
    client = TestClient(app)
    assert client.get("/healthz/homelab").status_code == 404
    assert client.get("/homelab/status", headers=AUTH).status_code == 404


def test_healthz_is_public_route():
    assert auth.is_public("GET", "/healthz/homelab")
    assert not auth.is_public("POST", "/healthz/homelab")
    assert not auth.is_public("GET", "/homelab/status")


def test_status_and_watch_require_bearer(api):
    assert api.get("/homelab/status").status_code == 401
    assert api.post("/homelab/watch").status_code == 401
    assert (
        api.get("/homelab/status", headers={"Authorization": "Bearer x"}).status_code
        == 401
    )


def test_status_summarizes_without_hostnames(api, failing_ha):
    body = api.get("/homelab/status", headers=AUTH).json()
    assert body["sources"]["ha"] == {
        "configured": True,
        "ok": False,
        "error": "HTTP 401",
    }
    assert body["sources"]["census"] == {"configured": True, "ok": True}
    assert body["sources"]["kuma"] == {"configured": False, "ok": None}
    assert body["counts"] == {"devices": 1, "randomized_devices": 0}
    assert "printer" not in json.dumps(body) and "192.0.2" not in json.dumps(body)


def _ha_obs(*entities):
    async def fake(cfg, now, **kw):
        return Observation(now=NOW, configured=frozenset({"ha"}), ha=tuple(entities))

    return fake


def test_status_counts_match_the_daily_report(api, monkeypatch, brain_db):
    """Watched entities only, unavailable and unknown apart, like the report;
    the ignore list (profile, local file and Claude overrides) is counted."""
    monkeypatch.setattr(
        sources,
        "observe",
        _ha_obs(
            EntityState("sensor.a", "unavailable", "A"),
            EntityState("sensor.b", "unknown", "B"),
            EntityState("sensor.c", "on", "C"),
            EntityState("sensor.dead", "unavailable", "Dead"),
            EntityState("sensor.quiet", "unknown", "Quiet"),
        ),
    )
    brain_db.homelab_put(
        "settings", {"ignore_entities": ["sensor.dead", "sensor.quiet"]}
    )
    body = api.get("/homelab/status", headers=AUTH).json()
    assert body["counts"] == {
        "entities": 5,
        "unavailable": 1,
        "unknown": 1,
        "ignored": 2,
    }


def test_status_and_daily_report_give_the_same_counts(api, monkeypatch):
    """The 74-against-8 bug: two surfaces counted the same states apart."""
    entities = (
        EntityState("sensor.a", "unavailable", "A"),
        EntityState("sensor.a2", "unavailable", "A2"),
        EntityState("sensor.b", "unknown", "B"),
        EntityState("sensor.c", "on", "C"),
    )
    monkeypatch.setattr(sources, "observe", _ha_obs(*entities))
    counts = api.get("/homelab/status", headers=AUTH).json()["counts"]
    obs = Observation(now=NOW, configured=frozenset({"ha"}), ha=entities)
    line = render_home(obs, WatchConfig()).splitlines()[0]
    assert line == (
        f"Home Assistant: {counts['entities']} entities, "
        f"{counts['unavailable']} unavailable, {counts['unknown']} unknown"
    )


def test_a_local_file_edit_reaches_the_api_without_a_restart(
    brain_db, monkeypatch, tmp_path
):
    """The watch and /home re-read local_file on every use; on 2026-12-21 the
    routes kept the copy from startup (60 ignores against the watch's 34)."""
    monkeypatch.setattr(llm_proxy, "PROXY_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(
        sources, "observe", _ha_obs(EntityState("sensor.x", "unavailable", "X"))
    )
    local = tmp_path / "ha-local.yaml"
    local.write_text("ignore_entities: [sensor.x]\n")
    block = {"home_assistant": {**BLOCK["home_assistant"], "local_file": str(local)}}
    app = create_app(brain_db=brain_db)
    init_profile(
        app,
        brain_db,
        profile=Profile(name="t", raw={"homelab": block}),
        soul_path=str(tmp_path / "soul.md"),
    )
    client = TestClient(app)

    def seen():
        counts = client.get("/homelab/status", headers=AUTH).json()["counts"]
        settings = client.get("/homelab/settings", headers=AUTH).json()
        return (
            counts["unavailable"],
            counts["ignored"],
            settings["effective"]["ignore_entities"],
        )

    assert seen() == (0, 1, 1)
    local.write_text("ignore_entities: []\n")
    assert seen() == (1, 0, 0)
    # a file broken after startup is named, not silently kept or dropped
    local.write_text("ignore_entities: 5\n")
    health = client.get("/healthz/homelab").json()
    assert "ha_local_file" in health["problems"]


def test_watch_runs_now(api, failing_ha, monkeypatch):
    sent = []

    async def sink(text):
        sent.append(text)
        return True

    monkeypatch.setattr(telegram, "notify", sink)
    out = api.post("/homelab/watch", headers=AUTH).json()
    assert out["status"] == "ok" and out["errors"] == {"ha": "HTTP 401"}
    assert api.get("/healthz/homelab").json()["last_run"] is not None


def test_healthz_anonymous_has_no_error_text_or_urls(api, failing_ha):
    api.post("/homelab/watch", headers=AUTH)
    resp = api.get("/healthz/homelab")
    assert resp.status_code == 200
    body = resp.json()
    blob = json.dumps(body)
    assert body["status"] == "degraded"
    # Structural, not substring: the 401 reason must not reach an anonymous
    # caller, but a bare "401" can appear in a timestamp.
    for name, entry in body["sources"].items():
        assert "error" not in entry, name
        assert all(not isinstance(v, str) or "://" not in v for v in entry.values())
    assert "192.0.2" not in blob and HA_TOKEN not in blob and "http" not in blob


def test_healthz_contract_for_the_dashboard(api, failing_ha):
    api.post("/homelab/watch", headers=AUTH)
    sources_ = api.get("/healthz/homelab").json()["sources"]
    assert sources_["kuma"]["configured"] is False and sources_["kuma"]["ok"] is None
    assert sources_["ha"]["configured"] is True and sources_["ha"]["ok"] is False
    assert sources_["census"]["configured"] is True and sources_["census"]["ok"] is True
    assert set(sources_["ha"]) == {"configured", "ok", "last_success", "failures"}


def test_healthz_bearer_gets_error_text(api, failing_ha):
    api.post("/homelab/watch", headers=AUTH)
    body = api.get("/healthz/homelab", headers=AUTH).json()
    assert body["sources"]["ha"]["error"] == "HTTP 401"
    blob = json.dumps(body)
    assert "192.0.2" not in blob and HA_TOKEN not in blob


def test_healthz_wrong_bearer_is_anonymous(api, failing_ha):
    api.post("/homelab/watch", headers=AUTH)
    body = api.get("/healthz/homelab", headers={"Authorization": "Bearer nope"}).json()
    assert "error" not in body["sources"]["ha"]


def test_healthz_disabled_when_env_unset(brain_db, tmp_path):
    app = create_app(brain_db=brain_db)
    init_profile(
        app,
        brain_db,
        profile=Profile(
            name="t",
            raw={"homelab": {"home_assistant": {"url": "", "token": ""}}},
        ),
        soul_path=str(tmp_path / "soul.md"),
    )
    body = TestClient(app).get("/healthz/homelab").json()
    assert body["status"] == "disabled"
    assert all(
        s["configured"] is False and s["ok"] is None for s in body["sources"].values()
    )


# ─── generators ─────────────────────────────────────────────────────


def test_generators_registered():
    assert generators.GENERATORS["homelab_watch"] is generators.homelab_watch_generator
    assert (
        generators.GENERATORS["homelab_report"] is generators.homelab_report_generator
    )


@pytest.fixture()
def gen_rig(brain_db, monkeypatch):
    sent = []

    async def sink(text):
        sent.append(text)
        return True

    async def sink_long(text):
        sent.append(text)
        return (1, 1)

    monkeypatch.setattr(telegram, "notify", sink)
    monkeypatch.setattr(telegram, "notify_long", sink_long)
    observed = []

    async def fake_observe(cfg, now, **kw):
        observed.append(now)
        return Observation(now=NOW, configured=frozenset({"census"}), census=CENSUS)

    monkeypatch.setattr(sources, "observe", fake_observe)

    def use(block):
        monkeypatch.setattr(
            tenant_profile,
            "load_profile",
            lambda name=None, **kw: Profile(
                name="t", raw={"homelab": block} if block else {}
            ),
        )

    return use, sent, observed


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["homelab_watch", "homelab_report"])
@pytest.mark.parametrize(
    "block", [None, {"census": {"url": ""}, "home_assistant": {"url": "", "token": ""}}]
)
async def test_generators_are_silent_noops_unconfigured(brain_db, gen_rig, kind, block):
    use, sent, observed = gen_rig
    use(block)
    await generators.GENERATORS[kind](brain_db)
    assert sent == [] and observed == []


@pytest.mark.asyncio
async def test_watch_generator_runs_and_stays_quiet_on_baseline(brain_db, gen_rig):
    use, sent, observed = gen_rig
    use({"census": {"url": "http://192.0.2.7"}})
    await generators.homelab_watch_generator(brain_db)
    assert len(observed) == 1 and sent == []
    assert brain_db.homelab_get("watch") is not None


@pytest.mark.asyncio
async def test_report_generator_sends_a_digest(brain_db, gen_rig):
    use, sent, observed = gen_rig
    use({"census": {"url": "http://192.0.2.7"}})
    await generators.homelab_report_generator(brain_db)
    assert len(sent) == 1 and sent[0].startswith("Homelab daily report")


@pytest.fixture()
def recorded(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        generators,
        "_record_status",
        lambda db, sid, status, when=None: seen.update({sid: status}),
    )
    return seen


def _failing(monkeypatch, sources_failed):
    async def fake(cfg, now, **kw):
        return Observation(
            now=NOW,
            configured=frozenset({"ha", "census"}),
            census=None if "census" in sources_failed else CENSUS,
            errors={s: "HTTP 401" for s in sources_failed},
        )

    monkeypatch.setattr(sources, "observe", fake)


TWO = {
    "home_assistant": {"url": "http://192.0.2.5:8123", "token": HA_TOKEN},
    "census": {"url": "http://192.0.2.7"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["homelab_watch", "homelab_report"])
async def test_schedule_status_is_error_when_every_source_failed(
    brain_db, gen_rig, monkeypatch, recorded, kind
):
    from scheduler import status_kind

    use, _sent, _obs = gen_rig
    use(TWO)
    _failing(monkeypatch, {"ha", "census"})
    await generators.GENERATORS[kind](brain_db, schedule_id=kind)
    text = recorded[kind]
    assert status_kind(text) == "error"
    assert "census" in text and "ha" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["homelab_watch", "homelab_report"])
async def test_schedule_status_names_a_partial_outage(
    brain_db, gen_rig, monkeypatch, recorded, kind
):
    from scheduler import status_kind

    use, _sent, _obs = gen_rig
    use(TWO)
    _failing(monkeypatch, {"ha"})
    await generators.GENERATORS[kind](brain_db, schedule_id=kind)
    text = recorded[kind]
    assert status_kind(text) == "ok" and "sources failed: ha" in text


def test_half_configured_source_is_warned_once_at_mount(brain_db, caplog, tmp_path):
    app = create_app(brain_db=brain_db)
    block = {"home_assistant": {"url": "http://192.0.2.5:8123", "token": ""}}
    with caplog.at_level("WARNING", logger="clawrange.homelab"):
        init_profile(
            app,
            brain_db,
            profile=Profile(name="t", raw={"homelab": block}),
            soul_path=str(tmp_path / "soul.md"),
        )
    msgs = [
        r.getMessage() for r in caplog.records if "partly configured" in r.getMessage()
    ]
    assert len(msgs) == 1 and "ha" in msgs[0]
    assert "192.0.2" not in caplog.text


# ─── snooze and quiet mode routes (TR-031) ─────────────────────────

MONITORS = (Monitor("1", "Router", 1, 1.0), Monitor("2", "NAS", 0, 0.9))


@pytest.fixture()
def mute_api(brain_db, monkeypatch, tmp_path):
    """The homelab routes with HA and Kuma configured and a fake Telegram."""
    monkeypatch.setattr(llm_proxy, "PROXY_AUTH_TOKEN", TOKEN)
    block = {**BLOCK, "kuma": {"url": "https://192.0.2.6", "slug": "home"}}
    app = create_app(brain_db=brain_db)
    init_profile(
        app,
        brain_db,
        profile=Profile(name="t", raw={"homelab": block}),
        soul_path=str(tmp_path / "soul.md"),
    )
    sent = []

    async def sink(text):
        sent.append(text)
        return True

    async def observe(cfg, now, **kw):
        return Observation(now=NOW, configured=frozenset({"kuma"}), kuma=MONITORS)

    async def ha_states(cfg, **kw):
        return (EntityState("sensor.door", "unavailable", "Door"),)

    async def monitors(cfg, **kw):
        return MONITORS

    monkeypatch.setattr(telegram, "notify", sink)
    monkeypatch.setattr(sources, "observe", observe)
    monkeypatch.setattr(sources, "fetch_ha_states", ha_states)
    monkeypatch.setattr(sources, "fetch_kuma", monitors)
    client = TestClient(app)
    client.sent = sent
    return client


def test_snooze_an_entity_then_list_and_end_it(mute_api):
    resp = mute_api.post(
        "/homelab/snooze",
        json={"target": "Sensor.Door", "minutes": 60},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["key"] == "ha:sensor.door"
    snoozed = mute_api.get("/homelab/mutes", headers=AUTH).json()["snoozed"]
    assert [s["key"] for s in snoozed] == ["ha:sensor.door"]
    mute_api.post(
        "/homelab/snooze", json={"target": "sensor.door", "minutes": 0}, headers=AUTH
    )
    assert mute_api.get("/homelab/mutes", headers=AUTH).json()["snoozed"] == []


def test_snooze_a_kuma_monitor_by_name(mute_api):
    resp = mute_api.post(
        "/homelab/snooze", json={"target": "nas", "minutes": 30}, headers=AUTH
    )
    assert resp.json()["key"] == "kuma:2"


@pytest.mark.parametrize(
    "body",
    [
        {"target": "no such monitor", "minutes": 30},
        {"target": "sensor.door", "minutes": -1},
        {"target": "sensor.door", "minutes": 7 * 24 * 60 + 1},
        {"target": "sensor.door", "minutes": "30"},
        {"target": "", "minutes": 30},
    ],
)
def test_bad_snooze_is_a_400(mute_api, body):
    resp = mute_api.post("/homelab/snooze", json=body, headers=AUTH)
    assert resp.status_code == 400


def test_quiet_mode_holds_watch_alerts_until_it_ends(mute_api, monkeypatch):
    mute_api.post("/homelab/watch", headers=AUTH)  # learns the baseline
    router_down = (Monitor("1", "Router", 0, 0.9), MONITORS[1])

    async def observe(cfg, now, **kw):
        return Observation(now=NOW, configured=frozenset({"kuma"}), kuma=router_down)

    monkeypatch.setattr(sources, "observe", observe)
    resp = mute_api.post("/homelab/quiet", json={"minutes": 30}, headers=AUTH)
    assert resp.json()["quiet_until"]
    out = mute_api.post("/homelab/watch", headers=AUTH).json()
    assert out["suppressed"] == 0 and out["delivered"] is None
    assert mute_api.sent == []
    mute_api.post("/homelab/quiet", json={"minutes": 0}, headers=AUTH)
    assert mute_api.get("/homelab/mutes", headers=AUTH).json()["quiet_until"] is None
    mute_api.post("/homelab/watch", headers=AUTH)
    assert any("Router is DOWN" in text for text in mute_api.sent)
    too_long = mute_api.post("/homelab/quiet", json={"minutes": 241}, headers=AUTH)
    assert too_long.status_code == 400


def test_mute_routes_need_the_token(mute_api):
    assert mute_api.get("/homelab/mutes").status_code == 401
    assert mute_api.post("/homelab/quiet", json={"minutes": 5}).status_code == 401


def test_mute_routes_want_a_json_object(mute_api):
    for path in ("/homelab/snooze", "/homelab/quiet"):
        assert mute_api.post(path, json=[1], headers=AUTH).status_code == 400


def test_mute_routes_need_a_configured_homelab(brain_db, monkeypatch, tmp_path):
    monkeypatch.setattr(llm_proxy, "PROXY_AUTH_TOKEN", TOKEN)
    app = create_app(brain_db=brain_db)
    init_profile(
        app,
        brain_db,
        profile=Profile(name="t", raw={"homelab": {}}),
        soul_path=str(tmp_path / "soul.md"),
    )
    client = TestClient(app)
    resp = client.post("/homelab/quiet", json={"minutes": 5}, headers=AUTH)
    assert resp.status_code == 409
