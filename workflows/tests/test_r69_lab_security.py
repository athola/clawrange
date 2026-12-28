"""The security summary on old or missing router data, and confirming a
rollback after the history moved on."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from homelab import security, security_service
from homelab.config import HomelabConfig
from homelab.models import (
    Census,
    Device,
    EntityState,
    Observation,
    WatchConfig,
    WatchState,
)

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
FRESH = NOW - timedelta(hours=1)
OLD = NOW - timedelta(days=30)
CENSUS = Census(
    when=FRESH,
    devices=(Device("00:00:5E:00:53:01", "192.0.2.10", "printer", "br", "", True),),
    mgmt_ports=(22,),
    router_version="7.16.1",
    kev=(),
    ports_when=FRESH,
    router_when=FRESH,
    kev_when=FRESH,
)


def _summary(census=CENSUS, *, ha=None, watch=None, errors=None):
    obs = Observation(
        now=NOW,
        configured=frozenset({"census"} if ha is None else {"census", "ha"}),
        census=census,
        ha=ha,
        errors=errors or {},
    )
    return security.security_summary(
        obs, WatchState(baseline_ports=[22]), watch or WatchConfig()
    )


def _levels(out):
    return {f["key"]: f["level"] for f in out["findings"]}


def test_fresh_whole_data_is_ok():
    assert _summary()["overall"] == "ok"


@pytest.mark.parametrize("part", ["ports", "router", "kev"])
def test_a_month_old_part_warns(part):
    out = _summary(replace(CENSUS, **{f"{part}_when": OLD}))
    assert _levels(out)[f"census:stale:{part}"] == "warn"
    assert "720h old" in out["findings"][0]["text"]
    assert out["overall"] == "attention"


@pytest.mark.parametrize(
    ("part", "field"),
    [("ports", "mgmt_ports"), ("router", "router_version"), ("kev", "kev")],
)
def test_a_part_that_was_never_published_is_partial(part, field):
    out = _summary(replace(CENSUS, **{field: None, f"{part}_when": None}))
    assert _levels(out)[f"census:missing:{part}"] == "info"
    assert out["overall"] == "partial"


def test_an_unreadable_part_is_not_also_called_missing():
    out = _summary(
        replace(CENSUS, mgmt_ports=None, ports_when=None),
        errors={"census.ports": "HTTP 500"},
    )
    assert "census:missing:ports" not in _levels(out)
    assert out["overall"] == "attention"


def test_ignored_entities_are_not_pending_updates():
    ha = (
        EntityState("update.example_a", "on", "A"),
        EntityState("update.example_b", "on", "B"),
    )
    out = _summary(ha=ha, watch=WatchConfig(ignore_entities=("update.example_a",)))
    assert out["updates"]["pending"] == 1
    assert out["updates"]["items"][0]["entity_id"] == "update.example_b"


@pytest.mark.asyncio
async def test_a_rollback_code_never_undoes_a_later_change(brain_db):
    """Two long ids read the same once the summary is cut short."""
    cfg = HomelabConfig.from_block({"census": {"url": "http://192.0.2.7"}})
    codes = []

    async def notify(text):
        codes.append(text.split("5 minutes: ")[1][:6])
        return True

    security_service.reset()
    now = NOW

    async def propose(**change):
        nonlocal now
        now += timedelta(minutes=1)
        await security_service.propose(
            brain_db, cfg, change, dry_run=False, now=now, notify=notify
        )
        return codes[-1]

    async def ignore(entity):
        code = await propose(kind="ignore_entity", op="add", value=entity)
        await security_service.confirm(brain_db, cfg, code, now=now)

    first, second = (f"sensor.{'x' * 200}_{n}" for n in "ab")
    await ignore(first)
    rollback = await propose(kind="rollback")
    await ignore(second)
    with pytest.raises(ValueError, match="Settings changed"):
        await security_service.confirm(brain_db, cfg, rollback, now=now)
    kept = security_service.load_settings(brain_db)["ignore_entities"]
    assert kept == [first, second]
    security_service.reset()
