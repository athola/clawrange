"""A6: the pure replay engine (AC-2.3, AC-4.2, AC-4.4, AC-5.x, AC-6.2)."""

from __future__ import annotations

import random
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from brain_db import BrainDB
from errors import UpstreamError
from paper import models, store
from paper.models import Action, Bar, canonical_json
from paper.replay import align, plan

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


def _run(db, sleeve, cfg, frame, *, start=None):
    """One service-like step: rebuild from the store, plan both tracks."""
    prior = store.events(db, sleeve.track)
    prior_bh = store.events(db, sleeve.benchmark_track)
    evs = plan(sleeve, cfg, frame, prior, start=start)
    evs += plan(sleeve, cfg, frame, prior_bh, start=start, benchmark=True)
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
    evs = plan(sl, cfg, frame, [], start=frame.dates[2])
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
    evs = plan(sl, cfg, frame, [], start=frame.dates[rng.randint(2, 10)])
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
    evs = plan(sl, cfg, frame, [], start=frame.dates[0], benchmark=True)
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
    evs = plan(sl, cfg, frame, [], start=frame.dates[2])
    dist = [e for e in evs if e["event"] == "distribution"]
    assert [d["bar_date"] for d in dist] == [frame.dates[3], frame.dates[4]]
    assert [it["phase"] for it in dist[0]["payload"]["items"]] == ["post_fill"]
    assert [it["phase"] for it in dist[1]["payload"]["items"]] == [
        "pre_fill",
        "post_fill",
    ]


def test_one_pass_equals_bar_by_bar_runs(brain_db, tmp_path):
    """AC-6.2: running late equals running every week (through the store)."""
    cfg, sl = _cfg(ETF)
    actions = {
        ("SPY", 4): (Action(_first(4), D("0.10")), Action(_later(4), D("0.05"))),
        ("SPY", 9): (Action(_later(9), D("0"), D("2")),),  # split
        ("AGG", 7): (Action(_later(7), D("0.03")),),
    }
    closes = {
        "SPY": ["10", "11", "12", "13", "14", "9", "4", "3", "8", "9", "10", "11"],
        "AGG": ["5"] * 12,
    }
    full = align(_series(closes, actions=actions))
    s0 = full.dates[2]

    _run(brain_db, sl, cfg, full, start=s0)
    other = BrainDB(str(tmp_path / "step.db"))
    other.init_db()
    try:
        for k in range(3, len(full.dates) + 1):
            cut = {a: c[:k] for a, c in closes.items()}
            _run(other, sl, cfg, align(_series(cut, actions=actions)), start=s0)
        for track in (sl.track, sl.benchmark_track):
            assert _dump(brain_db, track) == _dump(other, track)
        dumped = _dump(brain_db, sl.track)
        assert {"fill", "distribution", "signal", "mark"} <= {e[1] for e in dumped}
        assert len([e for e in dumped if e[1] == "fill"]) >= 3  # on, off, on
    finally:
        other._conn.close()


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
    _run(brain_db, sl, cfg, frame, start=frame.dates[2])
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
