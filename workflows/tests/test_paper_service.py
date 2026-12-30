"""A6 shell and A8 review lines: paper.service (AC-2.3, 3.5, 5.3, 6.3, 7.x)."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from decimal import Decimal

import pytest

from errors import UpstreamError
from paper import models, service, store
from paper.models import Bar
from paper.rules import months_back
from paper.sources import NotConfigured
from tests.helpers import PAPER_BLOCK

D = Decimal
TODAY = date(2026, 11, 30)  # a Monday, US/Eastern


def _cfg():
    cfg = models.parse_config(PAPER_BLOCK)
    assert cfg is not None
    return cfg


def _weekly(assets, first: date, last: date, *, step=7, base=100):
    out = {}
    for k, asset in enumerate(sorted(assets)):
        bars, day, i = [], first, 0
        while day <= last:
            px = D(base + k * 10 + i)
            iso = day.isoformat()
            first_day = (day - timedelta(days=4)).isoformat() if step == 7 else iso
            bars.append(Bar(iso, first_day, px, px + 1, px + 1))
            day += timedelta(days=step)
            i += 1
        out[asset] = bars
    return out


def _fake_kraken(last=date(2026, 11, 26)):
    async def fetch(assets, **kw):
        return _weekly(assets, last - timedelta(weeks=60), last)

    return fetch


class _FakeTiingo:
    def __init__(self, last=date(2026, 11, 27), error=None):
        self.last, self.error, self.starts = last, error, []

    async def __call__(self, tickers, *, key, start, today):
        if not key:
            raise NotConfigured("TIINGO_API_KEY not configured")
        if self.error:
            raise self.error
        self.starts.append(start)
        return _weekly(
            tickers, start + timedelta(days=(4 - start.weekday()) % 7), self.last
        )


async def _run(db, *, key="k", kraken=None, tiingo=None, today=TODAY):
    return await service.run_sleeves(
        db,
        _cfg(),
        today_et=today,
        tiingo_key=key,
        kraken=kraken or _fake_kraken(),
        tiingo=tiingo or _FakeTiingo(),
    )


@pytest.mark.asyncio
async def test_first_run_registers_both_tracks_on_the_same_bar(brain_db):
    out = await _run(brain_db)
    assert {r["status"] for r in out.values()} == {"ok"}
    cfg = _cfg()
    for sl in cfg.sleeves:
        a, b = (
            store.events(brain_db, sl.track),
            store.events(brain_db, sl.benchmark_track),
        )
        assert a[0]["event"] == b[0]["event"] == "register"
        assert a[0]["bar_date"] == b[0]["bar_date"]


@pytest.mark.asyncio
async def test_second_run_same_day_writes_nothing(brain_db):
    await _run(brain_db)
    out = await _run(brain_db)
    assert all(r["inserted"] == 0 for r in out.values())


@pytest.mark.asyncio
async def test_missing_key_is_not_configured_and_crypto_still_runs(brain_db):
    out = await _run(brain_db, key="")
    assert out["etf-dual-momentum"]["status"] == "not configured"
    assert out["crypto-trend"]["status"] == "ok"


@pytest.mark.asyncio
async def test_outage_writes_nothing_for_that_sleeve_only(brain_db):
    out = await _run(brain_db, tiingo=_FakeTiingo(error=UpstreamError("HTTP 503")))
    assert out["etf-dual-momentum"] == {
        "status": "failed",
        "source": "tiingo",
        "reason": "HTTP 503",
    }
    etf = next(s for s in _cfg().sleeves if s.source == "tiingo")
    assert store.events(brain_db, etf.track) == []
    assert out["crypto-trend"]["status"] == "ok"


@pytest.mark.asyncio
async def test_tiingo_window_reaches_the_dual_momentum_lookback(brain_db):
    """Start registration on a first-of-month bar: the fetched window must
    hold the 12-month lookback, or the rule silently never fires."""
    tiingo = _FakeTiingo(last=date(2026, 12, 4))
    await _run(brain_db, tiingo=tiingo, today=date(2026, 12, 7))
    etf = next(s for s in _cfg().sleeves if s.source == "tiingo")
    assert tiingo.starts == [months_back(date(2026, 12, 7), 14)]
    sig = [e for e in store.events(brain_db, etf.track) if e["event"] == "signal"]
    assert len(sig) == 1 and sig[0]["bar_date"] == "2026-12-04"


@pytest.mark.asyncio
async def test_existing_track_window_anchors_on_its_last_bar(brain_db):
    tiingo = _FakeTiingo()
    await _run(brain_db, tiingo=tiingo)
    later = _FakeTiingo(last=date(2027, 3, 5))
    await _run(brain_db, tiingo=later, today=date(2027, 3, 8))
    assert later.starts == [months_back(date(2026, 11, 27), 14)]


def _marks(db, sl, values):
    evs = [
        {
            "track": t,
            "rule_hash": sl.rule_hash,
            "bar_date": "2026-01-01",
            "event": "register",
            "payload": {"start_cash_cents": 5000},
        }
        for t in (sl.track, sl.benchmark_track)
    ]
    for i, (v, bv) in enumerate(values):
        day = (date(2026, 1, 1) + timedelta(weeks=i)).isoformat()
        for t, val in ((sl.track, v), (sl.benchmark_track, bv)):
            evs.append(
                {
                    "track": t,
                    "rule_hash": sl.rule_hash,
                    "bar_date": day,
                    "event": "mark",
                    "payload": {"value_cents": val, "peak_cents": 0},
                }
            )
    store.insert_events(db, evs)


def test_summary_lines_compute_returns_drawdown_and_excess(brain_db):
    cfg = _cfg()
    sl = cfg.sleeves[0]
    _marks(brain_db, sl, [(5000, 5000), (6000, 5200), (4500, 5100), (5500, 5500)])
    (line,) = service.summary_lines(brain_db, cfg)
    assert line.startswith(f"{sl.name} active since 2026-01-01:")
    assert "value $55.00" in line and "return +10.0%" in line
    assert "max drawdown 25.0%" in line  # 6000 -> 4500
    assert "benchmark +10.0%" in line and "excess +0.0 pp" in line
    assert "BTC" not in line and "$60.00" not in line  # no holdings or prices


def test_summary_marks_too_early_and_retired(brain_db):
    cfg = _cfg()
    sl = cfg.sleeves[0]
    _marks(brain_db, sl, [(5000, 5000), (5100, 5000)])
    other = models.parse_config({**PAPER_BLOCK, "fee_bps": 11})
    assert other is not None
    (line,) = service.summary_lines(brain_db, other)
    assert "retired" in line and "too early (2 marks)" in line


def test_paper_events_do_not_count_as_ledger_activity(brain_db):
    from ledger import store as ledger_store

    _marks(brain_db, _cfg().sleeves[0], [(5000, 5000)] * 4)
    assert ledger_store.count_since(brain_db, "2000-01-01") == 0


@pytest.mark.asyncio
async def test_replanned_events_fail_the_sleeve_and_write_nothing(
    brain_db, monkeypatch
):
    await _run(brain_db)
    sl = _cfg().sleeves[0]
    before = store.events(brain_db, sl.track)
    real = service.plan

    def replays(sleeve, cfg, frame, prior, **kw):
        new = real(sleeve, cfg, frame, prior, **kw)
        stored = [{**e, "track": sleeve.track, "rule_hash": "h"} for e in prior[:1]]
        return [*new, *stored]

    monkeypatch.setattr(service, "plan", replays)
    out = await _run(
        brain_db, kraken=_fake_kraken(date(2026, 12, 3)), today=date(2026, 12, 11)
    )
    assert out[sl.name]["status"] == "failed"
    assert store.events(brain_db, sl.track) == before


def _clock(monkeypatch, day: date):
    monkeypatch.setattr(store, "utcnow_iso", lambda: f"{day}T10:30:00+00:00")


@pytest.mark.asyncio
async def test_two_runs_at_once_both_succeed(brain_db):
    """A manual run during the scheduled one: the second finds nothing left."""
    both = asyncio.Event()
    waiting = []

    async def slow(assets, **kw):
        waiting.append(1)
        if len(waiting) == 2:
            both.set()
        await both.wait()
        return await _fake_kraken()(assets, **kw)

    outs = await asyncio.gather(
        _run(brain_db, key="", kraken=slow), _run(brain_db, key="", kraken=slow)
    )
    assert {o["crypto-trend"]["status"] for o in outs} == {"ok"}
    assert sorted(o["crypto-trend"]["inserted"] for o in outs) == [0, 6]


@pytest.mark.asyncio
async def test_a_new_fill_model_starts_new_tracks_beside_the_old(brain_db, monkeypatch):
    """GIVEN tracks stored under the first fill model
    WHEN the sleeves run under this one
    THEN the old events stay as they are and still verify, new tracks start,
    and the review keeps the two apart."""
    monkeypatch.setattr(models, "FILL_MODEL_VERSION", 1)
    monkeypatch.setattr("paper.replay.FILL_MODEL_VERSION", 1)
    old = _cfg().sleeves[0]
    _clock(monkeypatch, date(2026, 11, 30))
    await _run(brain_db, key="")
    monkeypatch.undo()
    old_events = store.events(brain_db, old.track)
    assert old_events[0]["payload"]["fill_model"] == 1

    new = _cfg().sleeves[0]
    assert new.track != old.track
    _clock(monkeypatch, date(2026, 12, 11))
    await _run(
        brain_db,
        key="",
        kraken=_fake_kraken(date(2026, 12, 3)),
        today=date(2026, 12, 11),
    )
    assert store.events(brain_db, old.track) == old_events
    assert store.verify_chain(brain_db)["ok"]
    assert store.events(brain_db, new.track)[0]["bar_date"] == "2026-12-03"
    lines = service.summary_lines(brain_db, _cfg())
    assert [line.split(":")[0] for line in lines] == [
        "crypto-trend retired since 2026-11-26",
        "crypto-trend active since 2026-12-03",
    ]
    assert "older fill rule" in lines[0] and "older fill rule" not in lines[1]


@pytest.mark.asyncio
async def test_a_rule_that_was_edited_and_put_back_shows_as_resumed(
    brain_db, monkeypatch
):
    async def run(block, last, today):
        cfg = models.parse_config({**block, "sleeves": block["sleeves"][:1]})
        assert cfg is not None
        _clock(monkeypatch, today)
        await service.run_sleeves(
            brain_db, cfg, today_et=today, tiingo_key="", kraken=_fake_kraken(last)
        )
        return service.summary_lines(brain_db, cfg)

    edited = {**PAPER_BLOCK, "fee_bps": 11}
    (line,) = await run(PAPER_BLOCK, date(2026, 10, 1), date(2026, 10, 9))
    assert "resumed" not in line and "late" not in line
    first, second = await run(edited, date(2026, 10, 8), date(2026, 10, 16))
    assert "resumed" not in first + second
    first, second = await run(PAPER_BLOCK, date(2026, 11, 26), date(2026, 12, 4))
    assert "active" in first and "resumed after another rule ran" in first
    assert "6 of 9 weeks recorded late" in first
    assert "resumed" not in second and "late" not in second


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source, newest, days_ok",
    # A Kraken bar is labelled with its first day and completes a week later;
    # a Tiingo bar is labelled with its last day.
    [("kraken", date(2026, 11, 19), 17), ("tiingo", date(2026, 11, 20), 12)],
)
async def test_stale_prices_fail_the_sleeve(brain_db, source, newest, days_ok):
    fakes = {"kraken": _fake_kraken(newest), "tiingo": _FakeTiingo(last=newest)}
    sl = next(s for s in _cfg().sleeves if s.source == source)

    async def run(age):
        out = await _run(
            brain_db, **{source: fakes[source]}, today=newest + timedelta(days=age)
        )
        return out[sl.name]

    late = await run(days_ok + 1)
    assert late["status"] == "failed"
    assert newest.isoformat() in late["reason"]
    assert store.events(brain_db, sl.track) == []
    assert (await run(days_ok))["status"] == "ok"
