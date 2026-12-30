"""Paper fixes from the PR #69 review: prices published late, impossible
prices and stable assets, with every registered rule hash unchanged."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import httpx
import pytest

from errors import UpstreamError
from paper import models, service, store
from paper.models import Daily
from paper.rules import weekly_from_daily
from paper.sources import fetch_kraken, fetch_tiingo
from tests.helpers import PAPER_BLOCK

D = Decimal


def _cfg():
    cfg = models.parse_config(PAPER_BLOCK)
    assert cfg is not None
    return replace(cfg, sleeves=cfg.sleeves[1:])  # the Tiingo sleeve only


def _days(first: date, last: date, skip=()) -> list[Daily]:
    """One row per weekday; the price is a function of the date only."""
    rows, day = [], first
    while day <= last:
        if day.weekday() < 5 and day not in skip:
            px = D(100 + day.toordinal() % 97)
            rows.append(Daily(day.isoformat(), px, px + 1, px + 1))
        day += timedelta(days=1)
    return rows


def _old_weekly(rows, *, today):
    """weekly_from_daily before weeks were held: a trailing week without a
    Friday row counted from Saturday on. Used to build tracks it stored."""
    newest = date.fromisoformat(rows[-1].date)
    next_friday = newest + timedelta(days=11 - newest.weekday())
    marker = Daily(next_friday.isoformat(), D(1), D(1), D(1))
    return weekly_from_daily([*rows, marker], today=today + timedelta(days=14))[:-1]


def _fetch(published: date, *, skip=(), weekly=weekly_from_daily, edit=None):
    async def fetch(tickers, *, key, start, today):
        rows = _days(start, published, skip)
        if edit:
            rows = [edit(r) for r in rows]
        return {t: weekly(rows, today=today) for t in tickers}

    return fetch


async def _run(db, today: date, fetch):
    with pytest.MonkeyPatch.context() as m:
        m.setattr(store, "utcnow_iso", lambda: f"{today}T10:30:00+00:00")
        out = await service.run_sleeves(
            db, _cfg(), today_et=today, tiingo_key="k", tiingo=fetch
        )
    (result,) = out.values()
    return result


def _marks(db) -> list[str]:
    track = _cfg().sleeves[0].track
    return [e["bar_date"] for e in store.events(db, track) if e["event"] == "mark"]


def _dump(db, track):
    return [(e["bar_date"], e["event"], e["payload"]) for e in store.events(db, track)]


@pytest.mark.asyncio
async def test_friday_prices_published_late_do_not_break_the_track(brain_db):
    await _run(brain_db, date(2026, 11, 28), _fetch(date(2026, 11, 27)))
    runs = [
        (date(2026, 12, 5), date(2026, 12, 3)),  # Saturday, Friday not published
        (date(2026, 12, 6), date(2026, 12, 4)),  # Sunday, Friday published
        (date(2026, 12, 12), date(2026, 12, 11)),
    ]
    for today, published in runs:
        assert (await _run(brain_db, today, _fetch(published)))["status"] == "ok"
    assert _marks(brain_db) == ["2026-11-27", "2026-12-04", "2026-12-11"]


@pytest.mark.asyncio
async def test_holiday_friday_is_labelled_thursday_once_the_next_week_trades(brain_db):
    skip = (date(2026, 12, 25),)
    await _run(brain_db, date(2026, 12, 19), _fetch(date(2026, 12, 18)))
    for today, published, last in [
        (date(2026, 12, 26), date(2026, 12, 24), "2026-12-18"),
        (date(2026, 12, 28), date(2026, 12, 24), "2026-12-18"),
        (date(2026, 12, 29), date(2026, 12, 28), "2026-12-24"),
    ]:
        result = await _run(brain_db, today, _fetch(published, skip=skip))
        assert result["status"] == "ok"
        assert _marks(brain_db)[-1] == last


@pytest.mark.asyncio
async def test_track_that_stored_a_holiday_thursday_waits_without_failing(brain_db):
    """Such a week, stored before weeks were held, is newer than every bar the
    source now offers until Monday's prices arrive."""
    skip = (date(2026, 12, 25),)
    thursday = date(2026, 12, 24)
    await _run(
        brain_db, date(2026, 12, 26), _fetch(thursday, skip=skip, weekly=_old_weekly)
    )
    assert _marks(brain_db) == ["2026-12-24"]
    waiting = await _run(brain_db, date(2026, 12, 28), _fetch(thursday, skip=skip))
    assert waiting == {"status": "ok", "inserted": 0}
    await _run(brain_db, date(2027, 1, 9), _fetch(date(2027, 1, 8), skip=skip))
    assert _marks(brain_db) == ["2026-12-24", "2027-01-01", "2027-01-08"]


@pytest.mark.asyncio
async def test_track_stuck_on_a_thursday_week_continues_from_it(brain_db):
    """GIVEN a track that stored a week under Thursday, before Friday's prices
    WHEN Friday and later weeks are published
    THEN the stored week stays as it is, the next week follows it, and
    Friday's distribution is credited exactly once."""
    sleeve = _cfg().sleeves[0]
    # April 30 is a Thursday: the week's Friday label is in the next month.
    thursday = date(2026, 4, 30)
    await _run(brain_db, date(2026, 4, 25), _fetch(date(2026, 4, 24)))
    await _run(brain_db, date(2026, 5, 2), _fetch(thursday, weekly=_old_weekly))
    stored = _dump(brain_db, sleeve.benchmark_track)
    assert stored[-1][0] == "2026-04-30"

    def ex_date(row: Daily) -> Daily:
        if row.date != "2026-05-01":
            return row
        return Daily(row.date, row.open, row.close, row.adj_close, D("0.5"))

    for today, published in [
        (date(2026, 5, 3), date(2026, 5, 1)),
        (date(2026, 5, 9), date(2026, 5, 8)),
        (date(2026, 5, 16), date(2026, 5, 15)),
    ]:
        result = await _run(brain_db, today, _fetch(published, edit=ex_date))
        assert result["status"] == "ok", result
    assert _marks(brain_db)[-3:] == ["2026-04-30", "2026-05-08", "2026-05-15"]
    after = _dump(brain_db, sleeve.benchmark_track)
    assert after[: len(stored)] == stored
    credits = [
        (day, item["date"])
        for day, event, payload in after
        if event == "distribution"
        for item in payload["items"]
    ]
    assert credits == [("2026-05-08", "2026-05-01")]
    # May's rebalance decision is made on the first week stored in May.
    signals = [d for d, e, _ in _dump(brain_db, sleeve.track) if e == "signal"]
    assert signals[-1] == "2026-05-08"
    assert store.verify_chain(brain_db)["ok"]


# ─── history cut short ──────────────────────────────────────────────


def _since(first: date, published: date):
    """Prices that begin at ``first``, whatever start was asked for."""

    async def fetch(tickers, *, key, start, today):
        rows = _days(max(start, first), published)
        return {t: weekly_from_daily(rows, today=today) for t in tickers}

    return fetch


def _signals(db) -> list[str]:
    track = _cfg().sleeves[0].track
    return [e["bar_date"] for e in store.events(db, track) if e["event"] == "signal"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "registered",
    [date(2026, 11, 7), date(2026, 11, 21)],  # with and without a stored signal
)
async def test_short_history_fails_the_run_instead_of_losing_the_month(
    brain_db, registered
):
    """GIVEN a running track and a reply cut to six months of prices
    WHEN December's first weekly bar needs its twelve month lookback
    THEN nothing is stored, and the next full reply makes the decision."""
    await _run(brain_db, registered, _fetch(registered - timedelta(days=1)))
    today, published = date(2026, 12, 12), date(2026, 12, 11)
    stored = _marks(brain_db)
    result = await _run(brain_db, today, _since(date(2026, 6, 1), published))
    assert result["status"] == "failed" and "history" in result["reason"]
    assert _marks(brain_db) == stored
    assert (await _run(brain_db, today, _fetch(published)))["status"] == "ok"
    assert _signals(brain_db)[-1] == "2026-12-04"


@pytest.mark.asyncio
async def test_track_registered_before_history_was_recorded_is_checked_too(brain_db):
    """Its register event has no history_from; its signals prove the depth."""
    sleeve = _cfg().sleeves[0]
    events = [
        {"event": "register", "payload": {"start_cash_cents": 5000}},
        {"event": "signal", "payload": {"target": {"SPY": "1"}, "changes": False}},
        {
            "event": "mark",
            "payload": {
                "cash_cents": 5000,
                "holdings": {},
                "peak_cents": 5000,
                "value_cents": 5000,
                "filled": {"SPY": "1"},
            },
        },
    ]
    base = {"rule_hash": sleeve.rule_hash, "bar_date": "2026-11-06"}
    for track in (sleeve.track, sleeve.benchmark_track):
        store.insert_events(brain_db, [{**base, "track": track, **e} for e in events])
    cut = _since(date(2026, 6, 1), date(2026, 12, 11))
    result = await _run(brain_db, date(2026, 12, 12), cut)
    assert result["status"] == "failed" and "history" in result["reason"]


@pytest.mark.asyncio
async def test_new_asset_warms_up_until_it_has_its_lookback(brain_db):
    """GIVEN an asset listed ten months before the sleeve starts
    WHEN the sleeve runs every week
    THEN every run succeeds and the first decision comes with the lookback."""
    listed = date(2026, 1, 12)
    friday = date(2026, 11, 13)
    while friday < date(2027, 3, 12):
        fetch = _since(listed, friday)
        result = await _run(brain_db, friday + timedelta(days=1), fetch)
        assert result["status"] == "ok", (friday, result)
        friday += timedelta(weeks=1)
    assert _signals(brain_db) == ["2027-02-05", "2027-03-05"]
    assert len(_marks(brain_db)) == 17


# ─── impossible prices ──────────────────────────────────────────────

BAD = ["0", "-5", "Infinity", "NaN", "sNaN"]


def _transport(body):
    return httpx.MockTransport(lambda r: httpx.Response(200, json=body))


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("field", [1, 4])
async def test_kraken_refuses_an_impossible_price(bad, field):
    row = [1764201600, "10", "12", "9", "11", "10", "1", 5]
    row[field] = bad
    body = {"error": [], "result": {"XXBTZUSD": [row], "last": row[0]}}
    with pytest.raises(UpstreamError, match="price"):
        await fetch_kraken(["BTC"], transport=_transport(body))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "bad"),
    [(f, b) for f in ("open", "close", "adjClose", "splitFactor") for b in BAD]
    + [("divCash", b) for b in BAD if b != "0"],
)
async def test_tiingo_refuses_an_impossible_number(field, bad):
    row = {"date": "2026-11-27", "open": 10, "close": 11, "adjClose": 11}
    row |= {"divCash": 0, "splitFactor": 1, field: bad}
    with pytest.raises(UpstreamError, match="price"):
        await fetch_tiingo(
            ["SPY"],
            key="k",
            start=date(2026, 11, 1),
            today=date(2026, 12, 2),
            transport=_transport([row]),
        )


@pytest.mark.parametrize("coin", sorted(models.KRAKEN_PAIRS))
def test_a_traded_coin_cannot_be_declared_stable(coin):
    with pytest.raises(models.PaperError, match=coin):
        models.parse_config({**PAPER_BLOCK, "stable_assets": ["USDC", coin]})


# ─── stored data ────────────────────────────────────────────────────


def test_rule_hashes_of_registered_sleeves_are_unchanged():
    """These change only with FILL_MODEL_VERSION or RULE_ENGINE_VERSION: any
    other change would start new tracks by accident."""
    cfg = models.parse_config(PAPER_BLOCK)
    assert cfg is not None
    assert {s.name: s.rule_hash for s in cfg.sleeves} == PINNED_RULES


PINNED_RULES = {
    "crypto-trend": "5c02a3432617095197bba45feba9a673b348a93b18bb5e8086590cbb603594f8",
    "etf-dual-momentum": (
        "4ca841b7b12f211671666d159e60aa1af4f1f2769f035efcc4202e4fecac576e"
    ),
}
