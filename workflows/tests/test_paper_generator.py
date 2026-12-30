"""A7/A8: the paper_sleeves generator and the review integration."""

from __future__ import annotations

import pytest

import generators
from paper import service
from tenant_profile import Profile
from tests.helpers import LEDGER_BLOCK, PAPER_BLOCK, log_ledger_entry, pending_descs


@pytest.fixture()
def paper_env(monkeypatch, brain_db):
    sent: list[str] = []
    runs: list[dict] = []
    result: dict = {"crypto-trend": {"status": "ok", "inserted": 6}}

    async def fake_notify(text):
        sent.append(text)
        return True

    async def fake_run(db, cfg, *, today_et, tiingo_key):
        runs.append({"today": today_et, "key": tiingo_key})
        return dict(result)

    monkeypatch.setattr("telegram.notify", fake_notify)
    monkeypatch.setattr(service, "run_sleeves", fake_run)
    monkeypatch.setattr(
        "tenant_profile.load_profile",
        lambda *a, **k: Profile(
            name="t", raw={"paper": PAPER_BLOCK, "ledger": LEDGER_BLOCK}
        ),
    )
    monkeypatch.setenv("TIINGO_API_KEY", "k")
    brain_db.upsert_schedule("paper_sleeves", "Paper", "paper_sleeves", "30 6 * * *")
    return {"sent": sent, "runs": runs, "result": result}


def _status(brain_db):
    return brain_db.get_schedule("paper_sleeves")["last_status"]


def test_registered_in_generators():
    assert generators.GENERATORS["paper_sleeves"] is generators.paper_sleeves_generator


@pytest.mark.asyncio
async def test_success_records_status_and_sends_nothing(paper_env, brain_db):
    await generators.paper_sleeves_generator(brain_db)
    assert _status(brain_db) == "ok (crypto-trend +6)"
    assert paper_env["sent"] == []
    assert paper_env["runs"][0]["key"] == "k"


@pytest.mark.asyncio
async def test_failure_alerts_once_per_day(paper_env, brain_db):
    paper_env["result"]["etf-dual-momentum"] = {
        "status": "failed",
        "source": "tiingo",
        "reason": "HTTP 503",
    }
    await generators.paper_sleeves_generator(brain_db)
    await generators.paper_sleeves_generator(brain_db)
    assert _status(brain_db).startswith("error: etf-dual-momentum (tiingo): HTTP 503")
    assert len(paper_env["sent"]) == 1
    assert (
        "etf-dual-momentum" in paper_env["sent"][0] and "tiingo" in paper_env["sent"][0]
    )


@pytest.mark.asyncio
async def test_no_paper_block_is_a_no_op(monkeypatch, brain_db):
    monkeypatch.setattr(
        "tenant_profile.load_profile", lambda *a, **k: Profile(name="t", raw={})
    )

    async def boom(*a, **k):
        raise AssertionError("must not run")

    monkeypatch.setattr(service, "run_sleeves", boom)
    await generators.paper_sleeves_generator(brain_db)


@pytest.mark.asyncio
async def test_queued_review_carries_paper_lines(paper_env, brain_db, monkeypatch):
    monkeypatch.setattr(
        service, "summary_lines", lambda db, cfg: ["crypto-trend active since x: ok"]
    )
    log_ledger_entry(brain_db)
    await generators.income_review_generator(brain_db)
    [desc] = pending_descs(brain_db=brain_db)
    assert "Paper (simulated, never traded): crypto-trend active since x: ok." in desc


@pytest.mark.asyncio
async def test_paper_activity_alone_still_nudges(paper_env, brain_db, monkeypatch):
    monkeypatch.setattr(service, "summary_lines", lambda db, cfg: ["line"])
    await generators.income_review_generator(brain_db)
    assert pending_descs(brain_db=brain_db) == []
    assert "No ledger entries since" in paper_env["sent"][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["invalid block", "unloadable profile"])
async def test_broken_config_is_an_error_not_a_skip(
    paper_env, brain_db, monkeypatch, how
):
    def load(*a, **k):
        if how == "unloadable profile":
            raise ValueError("bad yaml")
        return Profile(name="t", raw={"paper": {**PAPER_BLOCK, "fee_bps": -1}})

    monkeypatch.setattr("tenant_profile.load_profile", load)
    await generators.paper_sleeves_generator(brain_db)
    await generators.paper_sleeves_generator(brain_db)
    assert _status(brain_db).startswith("error: paper config")
    assert paper_env["runs"] == []
    assert len(paper_env["sent"]) == 1


@pytest.mark.asyncio
async def test_no_paper_block_says_so_on_the_schedule(paper_env, brain_db, monkeypatch):
    monkeypatch.setattr(
        "tenant_profile.load_profile", lambda *a, **k: Profile(name="t", raw={})
    )
    await generators.paper_sleeves_generator(brain_db)
    assert _status(brain_db) == "skipped: no paper block"
    assert paper_env["sent"] == []


@pytest.mark.asyncio
async def test_broken_hash_chain_stops_the_run_and_alerts(
    paper_env, brain_db, monkeypatch
):
    from paper import store

    monkeypatch.setattr(
        store, "verify_chain", lambda db: {"ok": False, "broken_id": 7, "rows": 6}
    )
    await generators.paper_sleeves_generator(brain_db)
    assert _status(brain_db).startswith("error: paper_events hash chain breaks at id 7")
    assert paper_env["runs"] == []
    assert len(paper_env["sent"]) == 1


def test_review_lines_name_a_broken_config(monkeypatch, brain_db):
    monkeypatch.setattr(
        "tenant_profile.load_profile",
        lambda *a, **k: Profile(name="t", raw={"paper": {"sleeves": []}}),
    )
    (line,) = generators._paper_lines(brain_db, None)
    assert "unavailable" in line


def test_review_lines_name_a_broken_chain(paper_env, brain_db, monkeypatch):
    from paper import store

    monkeypatch.setattr(service, "summary_lines", lambda db, cfg: ["fine"])
    monkeypatch.setattr(
        store, "verify_chain", lambda db: {"ok": False, "broken_id": 7, "rows": 6}
    )
    lines = generators._paper_lines(brain_db, None)
    assert "fine" in lines and any("hash chain breaks at id 7" in x for x in lines)
