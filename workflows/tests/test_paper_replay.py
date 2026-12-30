"""A6: the pure replay engine (AC-2.3, AC-4.2, AC-4.4, AC-5.x, AC-6.2)."""

from __future__ import annotations

import json
import random
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from brain_db import BrainDB
from errors import UpstreamError
from paper import models, store
from paper.fills import State, rebalance
from paper.models import Action, Bar, canonical_json
from paper.replay import align, plan
from paper.rules import Frame

D = Decimal

CRYPTO = {
    "start_cash": 50,
    "fee_bps": 10,
    "slippage_bps": 5,
    "stable_assets": ["USDC"],
    "sleeves": [
        {
            "name": "ct",
            "rule": "sma_trend",
            "source": "kraken",
            "bar": "weekly",
            "signal_asset": "BTC",
            "sma_bars": 3,
            "risk_on": {"BTC": "2/3", "ETH": "1/3"},
            "risk_off": {"USDC": "1"},
            "benchmark": {"BTC": "2/3", "ETH": "1/3"},
        }
    ],
}
ETF = {
    "start_cash": 50,
    "fee_bps": 10,
    "slippage_bps": 5,
    "sleeves": [
        {
            "name": "et",
            "rule": "sma_trend",
            "source": "tiingo",
            "bar": "weekly",
            "signal_asset": "SPY",
            "sma_bars": 2,
            "risk_on": {"SPY": "1"},
            "risk_off": {"AGG": "1"},
            "benchmark": {"SPY": "1"},
        }
    ],
}
START = date(2026, 1, 9)


def _cfg(block):
    cfg = models.parse_config(block)
    assert cfg is not None
    return cfg, cfg.sleeves[0]


def _first(i: int) -> str:
    """The fill day of bar ``i`` in ``_series`` (its week's first day)."""
    return (START + timedelta(days=7 * i - 4)).isoformat()


def _later(i: int) -> str:
    """A later trading day in bar ``i``'s week."""
    return (START + timedelta(days=7 * i - 2)).isoformat()


def _series(closes: dict[str, list[str]], actions=None) -> dict[str, list[Bar]]:
    actions = actions or {}
    out: dict[str, list[Bar]] = {}
    for asset, cs in closes.items():
        bars = []
        for i, c in enumerate(cs):
            day = (START + timedelta(days=7 * i)).isoformat()
            acts = tuple(actions.get((asset, i), ()))
            # The open differs from the prior close, so a wrong-bar fill shows.
            bars.append(Bar(day, _first(i), D(c) + D("0.5"), D(c), D(c), acts))
        out[asset] = bars
    return out


def _ran(frame: Frame) -> str:
    """When the run after ``frame``'s last bar stores its events: the morning
    after a week labelled by its Friday, or a week after a Kraken label."""
    label = frame.dates[-1]
    days = 7 if next(iter(frame.bars.values()))[-1].first_day == label else 1
    return f"{date.fromisoformat(label) + timedelta(days=days)}T10:30:00+00:00"


def _cut(frame: Frame, k: int) -> Frame:
    return Frame(frame.dates[:k], {a: bs[:k] for a, bs in frame.bars.items()})


def _live(sleeve, cfg, frame, *, start, benchmark=False):
    """Every event of a track whose sleeve ran once after each bar."""
    prior: list[dict] = []
    for k in range(frame.dates.index(start) + 1, len(frame.dates) + 1):
        new = plan(sleeve, cfg, _cut(frame, k), prior, start=start, benchmark=benchmark)
        stamp = _ran(_cut(frame, k))
        for e in new:  # as the store gives them back
            payload = json.loads(canonical_json(e["payload"]))
            prior.append({**e, "payload": payload, "entry_ts": stamp})
    return prior


def _run(db, sleeve, cfg, frame, *, start=None, at=None):
    """One service-like step: rebuild from the store, plan both tracks."""
    stamp = at or _ran(frame)
    prior = store.events(db, sleeve.track)
    prior_bh = store.events(db, sleeve.benchmark_track)
    evs = plan(sleeve, cfg, frame, prior, start=start)
    evs += plan(sleeve, cfg, frame, prior_bh, start=start, benchmark=True)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(store, "utcnow_iso", lambda: stamp)
        out = store.insert_events(db, evs)
    assert out["duplicates"] == 0
    return evs


def _dump(db, track):
    return [
        (e["bar_date"], e["event"], canonical_json(e["payload"]))
        for e in store.events(db, track)
    ]


def test_first_run_registers_on_start_with_signal_and_mark_but_no_fill():
    cfg, sl = _cfg(CRYPTO)
    frame = align(_series({"BTC": ["10", "11", "12"], "ETH": ["1", "1", "1"]}))
    evs = plan(sl, cfg, frame, [], start=frame.dates[-1])
    assert [e["event"] for e in evs] == ["register", "signal", "mark"]
    assert {e["bar_date"] for e in evs} == {frame.dates[-1]}
    reg = evs[0]["payload"]
    assert reg["start_cash_cents"] == 5000 and reg["spec"]["name"] == "ct"
    assert "USDC priced at 1.00" in reg["assumptions"]
    assert evs[2]["payload"]["value_cents"] == 5000


def test_warmup_bars_before_start_write_nothing():
    cfg, sl = _cfg(CRYPTO)
    frame = align(_series({"BTC": ["10"] * 6, "ETH": ["1"] * 6, "USDC": ["1"] * 6}))
    evs = plan(sl, cfg, frame, [], start=frame.dates[3])
    assert min(e["bar_date"] for e in evs) == frame.dates[3]


def test_fill_uses_the_next_bar_open_and_unchanged_signal_does_not_fill():
    cfg, sl = _cfg(CRYPTO)
    closes = {"BTC": ["10", "11", "12", "13", "14"], "ETH": ["1"] * 5}
    frame = align(_series(closes))
    evs = _live(sl, cfg, frame, start=frame.dates[2])
    fills = [e for e in evs if e["event"] == "fill"]
    assert len(fills) == 1  # risk-on held: later signals change nothing
    f = fills[0]
    assert f["bar_date"] == frame.dates[3]
    assert f["payload"]["signal_date"] == frame.dates[2]
    btc = next(t for t in f["payload"]["trades"] if t["asset"] == "BTC")
    assert D(btc["price"]) == frame.bars["BTC"][3].open
    signals = [e for e in evs if e["event"] == "signal"]
    assert [s["payload"]["changes"] for s in signals] == [True, False, False]


@pytest.mark.parametrize("seed", range(25))
def test_no_lookahead_on_random_series(seed):
    rng = random.Random(seed)
    cfg, sl = _cfg(CRYPTO)
    n = 30
    closes = {
        "BTC": [str(rng.randint(50, 150)) for _ in range(n)],
        "ETH": [str(rng.randint(5, 15)) for _ in range(n)],
        "USDC": ["1"] * n,
    }
    frame = align(_series(closes))
    evs = _live(sl, cfg, frame, start=frame.dates[rng.randint(2, 10)])
    idx = {d: i for i, d in enumerate(frame.dates)}
    assert any(e["event"] == "fill" for e in evs)
    for e in evs:
        if e["event"] == "fill":
            i = idx[e["bar_date"]]
            assert idx[e["payload"]["signal_date"]] == i - 1
            for t in e["payload"]["trades"]:
                assert D(t["price"]) == frame.bars[t["asset"]][i].open
        if e["event"] == "signal":
            assert e["payload"]["inputs"]["date"] == e["bar_date"]


def test_benchmark_buys_once_and_never_rebalances():
    cfg, sl = _cfg(CRYPTO)
    closes = {"BTC": ["10", "20", "5", "30", "2"], "ETH": ["1", "3", "1", "4", "1"]}
    frame = align(_series(closes))
    evs = _live(sl, cfg, frame, start=frame.dates[0], benchmark=True)
    assert evs[0]["track"] == sl.benchmark_track
    assert [e["bar_date"] for e in evs if e["event"] == "fill"] == [frame.dates[1]]
    assert [e["bar_date"] for e in evs if e["event"] == "signal"] == [frame.dates[0]]
    assert len([e for e in evs if e["event"] == "mark"]) == 5


def test_fill_day_and_later_actions_share_one_distribution_event():
    cfg, sl = _cfg(ETF)
    # Bar 2 signals risk-on; bar 3 fills SPY at its open. SPY pays on the
    # fill day (pre-fill qty: none held, so no credit) and later that week.
    actions = {
        ("SPY", 3): (Action(_first(3), D("0.10")), Action(_later(3), D("0.20"))),
        ("SPY", 4): (Action(_first(4), D("0.10")), Action(_later(4), D("0.20"))),
    }
    closes = {"SPY": ["10", "11", "12", "13", "14"], "AGG": ["5"] * 5}
    frame = align(_series(closes, actions=actions))
    evs = _live(sl, cfg, frame, start=frame.dates[2])
    dist = [e for e in evs if e["event"] == "distribution"]
    assert [d["bar_date"] for d in dist] == [frame.dates[3], frame.dates[4]]
    assert [it["phase"] for it in dist[0]["payload"]["items"]] == ["post_fill"]
    assert [it["phase"] for it in dist[1]["payload"]["items"]] == [
        "pre_fill",
        "post_fill",
    ]


OUTAGE_CLOSES = {
    "SPY": ["10", "11", "12", "13", "14", "9", "4", "3", "8", "9", "10", "11"],
    "AGG": ["5"] * 12,
}
OUTAGE_ACTIONS = {
    ("SPY", 4): (Action(_first(4), D("0.10")), Action(_later(4), D("0.05"))),
    ("SPY", 9): (Action(_later(9), D("0"), D("2")),),  # split
    ("AGG", 7): (Action(_later(7), D("0.03")),),
}


@pytest.mark.parametrize("block", [ETF, CRYPTO], ids=["etf", "crypto"])
@pytest.mark.parametrize("stopped", range(3, 12))
def test_catching_up_in_one_pass_or_many_gives_the_same_track(
    brain_db, tmp_path, block, stopped
):
    """AC-6.2: GIVEN a sleeve that ran weekly and then stopped
    WHEN it catches up in one pass, or bar by bar
    THEN both tracks are the same, fills of the signals it had stored
    before it stopped included."""
    cfg, sl = _cfg(block)
    closes = dict(OUTAGE_CLOSES)
    if block is CRYPTO:
        closes = {"BTC": closes["SPY"], "ETH": closes["AGG"], "USDC": ["1"] * 12}
        full = align(_crypto(closes))
    else:
        full = align(_series(closes, actions=OUTAGE_ACTIONS))
    s0, n = full.dates[2], len(full.dates)
    late = _ran(full)
    other = BrainDB(str(tmp_path / "step.db"))
    other.init_db()
    try:
        for db in (brain_db, other):
            for k in range(3, stopped + 1):
                _run(db, sl, cfg, _cut(full, k), start=s0)
        _run(brain_db, sl, cfg, full, at=late)
        for k in range(stopped + 1, n + 1):
            _run(other, sl, cfg, _cut(full, k), at=late)
        for track in (sl.track, sl.benchmark_track):
            assert _dump(brain_db, track) == _dump(other, track)
        assert store.verify_chain(brain_db)["ok"]
        # The benchmark decides once, so an outage never changes its record.
        weekly = _live(sl, cfg, full, start=s0, benchmark=True)
        assert _dump(brain_db, sl.benchmark_track) == [
            (e["bar_date"], e["event"], canonical_json(e["payload"])) for e in weekly
        ]
    finally:
        other._conn.close()


def _crypto(closes: dict[str, list[str]]) -> dict[str, list[Bar]]:
    """Kraken weeks: labelled by the Thursday they open on."""
    first = date(2026, 1, 8)
    return {
        asset: [
            Bar(day, day, D(c) + D("0.5"), D(c), D(c))
            for i, c in enumerate(cs)
            for day in [(first + timedelta(weeks=i)).isoformat()]
        ]
        for asset, cs in closes.items()
    }


@pytest.mark.parametrize("seed", range(15))
def test_no_fill_is_priced_before_its_signal_was_stored(brain_db, seed):
    """Random prices, runs on random days, for both sources and tracks."""
    rng = random.Random(seed)
    n = 24
    up_down = [str(rng.randint(50, 150)) for _ in range(n)]
    for block, bars, opens in (
        (CRYPTO, _crypto({"BTC": up_down, "ETH": ["9"] * n, "USDC": ["1"] * n}), "00"),
        (ETF, _series({"SPY": up_down, "AGG": ["9"] * n}), "14"),
    ):
        cfg, sl = _cfg(block)
        frame = align(bars)
        week = 7 if block is CRYPTO else 1  # days from the label to the end
        day = date.fromisoformat(frame.dates[3]) + timedelta(days=week)
        while True:
            done = [
                d
                for d in frame.dates
                if date.fromisoformat(d) + timedelta(days=week) <= day
            ]
            cut = _cut(frame, len(done))
            at = f"{day}T06:30:00+00:00"
            _run(brain_db, sl, cfg, cut, start=cut.dates[-1], at=at)
            if len(done) == n:
                break
            day += timedelta(days=rng.choice([1, 1, 1, 2, 9, 30]))
        fills = 0
        for track in (sl.track, sl.benchmark_track):
            events = store.events(brain_db, track)
            stored = {
                e["bar_date"]: e["entry_ts"] for e in events if e["event"] == "signal"
            }
            for e in (e for e in events if e["event"] == "fill"):
                fills += 1
                opened = f"{e['payload']['price_day']}T{opens}:00:00+00:00"
                assert stored[e["payload"]["signal_date"]] < opened
        assert fills


def test_a_crypto_fill_waits_for_the_week_that_opens_after_its_signal():
    """The next week opens as the last one closes, hours before the run."""
    cfg, sl = _cfg(CRYPTO)
    frame = align(_crypto({"BTC": ["10", "11", "12", "13", "14"], "ETH": ["1"] * 5}))
    prior = _live(sl, cfg, frame, start=frame.dates[2])
    (fill,) = [e for e in prior if e["event"] == "fill"]
    assert fill["bar_date"] == frame.dates[4]
    assert fill["payload"]["signal_date"] == frame.dates[2]
    signals = [e["payload"]["changes"] for e in prior if e["event"] == "signal"]
    assert signals == [True, False, False]  # waiting is not a new decision


@pytest.mark.parametrize(
    ("stored", "bar"),
    [("2026-01-26T14:29:00+00:00", 3), ("2026-01-26T14:30:00+00:00", 4)],
)
def test_an_etf_signal_stored_before_monday_opens_fills_that_monday(stored, bar):
    cfg, sl = _cfg(ETF)
    frame = align(_series({"SPY": ["10", "11", "12", "13", "14"], "AGG": ["5"] * 5}))
    assert frame.bars["SPY"][3].first_day == "2026-01-26"
    prior = [
        {**e, "payload": json.loads(canonical_json(e["payload"])), "entry_ts": stored}
        for e in plan(sl, cfg, _cut(frame, 3), [], start=frame.dates[2])
    ]
    fills = [e for e in plan(sl, cfg, frame, prior) if e["event"] == "fill"]
    assert [e["bar_date"] for e in fills] == [frame.dates[bar]]


def test_a_missed_run_never_fills_at_a_past_open():
    """GIVEN a new track and bars that all opened before it was planned
    THEN nothing is filled in that pass."""
    cfg, sl = _cfg(ETF)
    frame = align(_series(OUTAGE_CLOSES))
    evs = plan(sl, cfg, frame, [], start=frame.dates[2])
    assert "fill" not in {e["event"] for e in evs}
    assert {e["payload"]["value_cents"] for e in evs if e["event"] == "mark"} == {5000}


def test_the_order_of_assets_in_the_profile_changes_nothing(brain_db, tmp_path):
    """GIVEN weights listed in another order, so with the same rule hash
    THEN the fills are the same."""
    weights = {"ETH": "1/3", "BTC": "2/3"}
    swapped = {**CRYPTO["sleeves"][0], "risk_on": weights, "benchmark": weights}
    cfg, sl = _cfg(CRYPTO)
    cfg2, sl2 = _cfg({**CRYPTO, "sleeves": [swapped]})
    assert sl2.rule_hash == sl.rule_hash
    closes = {"BTC": ["150", "151", "152", "153"], "ETH": ["17"] * 4}
    frame = align(_series(closes))
    runs = [
        _live(s, c, frame, start=frame.dates[2]) for s, c in ((sl, cfg), (sl2, cfg2))
    ]
    assert runs[0] == runs[1]
    state = State(cash=D("50"))
    prices = {"BTC": D("150.37"), "ETH": D("17.03")}
    trades = [
        rebalance(state, s.weights("risk_on"), prices, cost_bps=15, places=8)
        for s in (sl, sl2)
    ]
    assert trades[0] == trades[1]


def test_rerun_with_nothing_new_plans_nothing(brain_db):
    cfg, sl = _cfg(CRYPTO)
    frame = align(_series({"BTC": ["10", "11", "12"], "ETH": ["1", "1", "1"]}))
    _run(brain_db, sl, cfg, frame, start=frame.dates[-1])
    assert _run(brain_db, sl, cfg, frame) == []


def test_new_bar_overlapping_the_last_processed_week_raises(brain_db):
    cfg, sl = _cfg(ETF)
    frame = align(_series({"SPY": ["10", "11"], "AGG": ["5", "5"]}))
    _run(brain_db, sl, cfg, frame, start=frame.dates[-1])
    # A late Friday row relabels the same week one day later.
    bars = {}
    for asset, bs in frame.bars.items():
        last = bs[-1]
        day = (date.fromisoformat(last.date) + timedelta(days=1)).isoformat()
        moved = Bar(day, last.first_day, last.open, last.close, last.adj_close)
        bars[asset] = [*bs, moved]
    with pytest.raises(UpstreamError, match="overlaps"):
        plan(sl, cfg, align(bars), store.events(brain_db, sl.track))


def test_align_trims_trailing_and_leading_but_rejects_interior_gaps():
    s = _series({"A": ["1", "2", "3", "4"], "B": ["1", "2", "3"]})
    f = align({"A": s["A"], "B": s["B"]})
    assert f.dates == [b.date for b in s["B"]]
    f2 = align({"A": s["A"], "B": s["A"][1:]})
    assert f2.dates == [b.date for b in s["A"][1:]]
    with pytest.raises(UpstreamError, match="disagree"):
        align({"A": s["A"], "B": [s["A"][0], s["A"][2], s["A"][3]]})


def test_filled_target_round_trips_through_the_store(brain_db):
    cfg, sl = _cfg(CRYPTO)
    frame = align(_series({"BTC": ["10", "11", "12", "13"], "ETH": ["1"] * 4}))
    _run(brain_db, sl, cfg, _cut(frame, 3), start=frame.dates[2])
    _run(brain_db, sl, cfg, frame)
    mark = [e for e in store.events(brain_db, sl.track) if e["event"] == "mark"][-1]
    assert {a: Fraction(w) for a, w in mark["payload"]["filled"].items()} == {
        "BTC": Fraction(2, 3),
        "ETH": Fraction(1, 3),
    }


def test_history_that_no_longer_reaches_the_last_bar_raises(brain_db):
    cfg, sl = _cfg(CRYPTO)
    frame = align(_series({"BTC": ["10", "11", "12"], "ETH": ["1", "1", "1"]}))
    first_two = align({a: bs[:2] for a, bs in frame.bars.items()})
    _run(brain_db, sl, cfg, first_two, start=frame.dates[1])
    later = align({a: bs[2:] for a, bs in frame.bars.items()})
    with pytest.raises(UpstreamError, match="no longer reaches"):
        plan(sl, cfg, later, store.events(brain_db, sl.track))
