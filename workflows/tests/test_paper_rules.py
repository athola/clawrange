"""paper.rules: weekly bars from daily rows and the two signal rules."""

import random
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction

from paper import models, rules
from paper.models import Bar, Daily
from tests.helpers import PAPER_BLOCK

_CFG = models.parse_config(PAPER_BLOCK)
assert _CFG is not None
CFG = _CFG
CRYPTO, ETF = CFG.sleeves
D = Decimal


def _bar(day: date, close, adj=None) -> Bar:
    c = D(str(close))
    return Bar(day.isoformat(), day.isoformat(), c, c, D(str(adj)) if adj else c)


def _frame(closes_by_asset: dict[str, list], start=date(2025, 1, 2), step=7):
    n = len(next(iter(closes_by_asset.values())))
    dates = [(start + timedelta(days=step * i)).isoformat() for i in range(n)]
    return rules.Frame(
        dates,
        {
            a: [_bar(date.fromisoformat(d), c) for d, c in zip(dates, cs, strict=True)]
            for a, cs in closes_by_asset.items()
        },
    )


# ─── weekly bars ────────────────────────────────────────────────────


def _daily(day: str, o, c, adj=None, div="0", split="1") -> Daily:
    return Daily(day, D(o), D(c), D(adj or c), D(div), D(split))


def test_weekly_from_daily_groups_mon_to_fri_and_drops_open_week():
    rows = [
        _daily("2026-11-16", "10", "11"),  # Mon
        _daily("2026-11-18", "11", "12", div="0.25"),  # Wed, distribution
        _daily("2026-11-20", "12", "13"),  # Fri
        _daily("2026-11-23", "13", "14"),  # Mon of a week still open
    ]
    bars = rules.weekly_from_daily(rows, today=date(2026, 11, 25))
    assert len(bars) == 1
    (bar,) = bars
    assert (bar.date, bar.first_day, bar.open, bar.close) == (
        "2026-11-20",
        "2026-11-16",
        D("10"),
        D("13"),
    )
    assert bar.actions == (models.Action("2026-11-18", D("0.25"), D("1")),)


def test_week_completes_on_saturday():
    rows = [_daily("2026-11-23", "1", "2"), _daily("2026-11-27", "2", "3")]
    assert rules.weekly_from_daily(rows, today=date(2026, 11, 27)) == []  # Friday
    (bar,) = rules.weekly_from_daily(rows, today=date(2026, 11, 28))  # Saturday
    assert bar.date == "2026-11-27"


def test_week_without_a_friday_row_waits_for_the_next_week():
    """A holiday Friday and prices published late look the same on Saturday."""
    rows = [_daily("2026-12-21", "1", "2"), _daily("2026-12-24", "2", "3")]
    assert rules.weekly_from_daily(rows, today=date(2026, 12, 26)) == []
    rows.append(_daily("2026-12-28", "3", "4"))
    assert rules.weekly_from_daily(rows, today=date(2026, 12, 28)) == []
    (bar,) = rules.weekly_from_daily(rows, today=date(2026, 12, 29))
    assert bar.date == "2026-12-24"


def test_today_row_is_ignored_even_in_a_complete_week():
    rows = [_daily("2026-11-27", "1", "2")]
    assert rules.weekly_from_daily(rows, today=date(2026, 11, 27)) == []


# ─── sma_trend ──────────────────────────────────────────────────────


def _crypto_frame(btc):
    return _frame({"BTC": btc, "ETH": [1] * len(btc), "USDC": [1] * len(btc)})


def test_sma_needs_warmup():
    assert rules.signal_for(CRYPTO, _crypto_frame([10] * 19), 18) is None


def test_sma_risk_on_and_off():
    up = _crypto_frame([10] * 19 + [20])
    target, inputs = rules.signal_for(CRYPTO, up, 19)
    assert target == {"BTC": Fraction(2, 3), "ETH": Fraction(1, 3)}
    assert inputs["close"] == D("20") and inputs["sma"] == D("10.5")
    assert len(inputs["closes"]) == 20
    down = _crypto_frame([10] * 19 + [5])
    assert rules.signal_for(CRYPTO, down, 19)[0] == {"USDC": Fraction(1)}
    flat = _crypto_frame([10] * 20)  # close == SMA is not above it
    assert rules.signal_for(CRYPTO, flat, 19)[0] == {"USDC": Fraction(1)}


# ─── dual_momentum ──────────────────────────────────────────────────


def _etf_frame(spy, agg, bil, start=date(2025, 1, 3)):
    return _frame({"SPY": spy, "AGG": agg, "BIL": bil}, start=start)


def test_dual_momentum_only_on_first_week_of_month():
    n = 60
    frame = _etf_frame([100 + i for i in range(n)], [100] * n, [100] * n)
    fired = [i for i in range(n) if rules.signal_for(ETF, frame, i)]
    months = [frame.dates[i][:7] for i in fired]
    assert len(months) == len(set(months))  # at most once a month
    for i in fired:
        assert frame.dates[i][:7] != frame.dates[i - 1][:7]


def test_dual_momentum_choices_and_ties():
    n = 60

    def pick(spy_end, agg_end, bil_end):
        frame = _etf_frame(
            [100] * (n - 1) + [spy_end],
            [100] * (n - 1) + [agg_end],
            [100] * (n - 1) + [bil_end],
        )
        i = next(
            i
            for i in range(n - 1, 0, -1)
            if frame.dates[i][:7] != frame.dates[i - 1][:7]
        )
        # Move the end prices onto the trigger bar.
        frame = _etf_frame(
            [100] * i + [spy_end] * (n - i),
            [100] * i + [agg_end] * (n - i),
            [100] * i + [bil_end] * (n - i),
        )
        target, inputs = rules.signal_for(ETF, frame, i)
        return next(iter(target)), inputs

    assert pick(110, 105, 101)[0] == "SPY"
    assert pick(100, 105, 101)[0] == "AGG"
    assert pick(100, 100, 101)[0] == "BIL"
    assert pick(101, 101, 101)[0] == "BIL"  # ties go to the safer asset
    _, inputs = pick(110, 105, 101)
    assert set(inputs["returns"]) == {"SPY", "AGG", "BIL"}
    assert inputs["lookback_date"] <= inputs["date"]


def test_dual_momentum_needs_twelve_months():
    frame = _etf_frame([100] * 40, [100] * 40, [100] * 40)
    assert all(rules.signal_for(ETF, frame, i) is None for i in range(40))


def test_months_back_clamps_day():
    assert rules.months_back(date(2026, 3, 31), 1) == date(2026, 2, 28)
    assert rules.months_back(date(2026, 1, 15), 12) == date(2025, 1, 15)


# ─── no lookahead (AC-4.2) ──────────────────────────────────────────


def test_signal_never_reads_future_bars():
    rng = random.Random(7)
    for sleeve, assets in (
        (CRYPTO, ("BTC", "ETH", "USDC")),
        (ETF, ("SPY", "AGG", "BIL")),
    ):
        n = 80
        base = {a: [rng.randint(50, 150) for _ in range(n)] for a in assets}
        for i in range(n - 1):
            future = {
                a: cs[: i + 1] + [rng.randint(1, 999) for _ in range(n - i - 1)]
                for a, cs in base.items()
            }
            assert rules.signal_for(sleeve, _frame(base), i) == rules.signal_for(
                sleeve, _frame(future), i
            )


def _adjusted(frame, asset, adj):
    """``frame`` with the asset's adjusted closes replaced, raw ones kept."""
    bars = [
        Bar(b.date, b.first_day, b.open, b.close, D(str(a)))
        for b, a in zip(frame.bars[asset], adj, strict=True)
    ]
    return rules.Frame(frame.dates, {**frame.bars, asset: bars})


def test_dual_momentum_ranks_on_adjusted_prices():
    """Distributions count: a flat raw price with a rising adjusted one wins."""
    n = 60
    flat = {a: [100] * n for a in ("SPY", "AGG", "BIL")}
    frame = _frame(flat, start=date(2025, 1, 3))
    i = next(
        k for k in range(n - 1, 53, -1) if frame.dates[k][:7] != frame.dates[k - 1][:7]
    )
    rising = [50 + k for k in range(n)]
    target, _ = rules.signal_for(ETF, _adjusted(frame, "SPY", rising), i)
    assert target == {"SPY": Fraction(1)}
    falling = [200 - k for k in range(n)]
    target, _ = rules.signal_for(ETF, _adjusted(frame, "SPY", falling), i)
    assert target != {"SPY": Fraction(1)}


def test_sma_trend_is_not_fooled_by_a_split():
    n = 20
    raw = [100] * (n - 1) + [55]  # 2:1 split on the last bar, really +10%
    frame = _frame({"BTC": raw, "ETH": [1] * n, "USDC": [1] * n})
    target, inputs = rules.signal_for(
        CRYPTO, _adjusted(frame, "BTC", [50] * (n - 1) + [55]), n - 1
    )
    assert inputs["regime"] == "risk_on" and target == CRYPTO.weights("risk_on")
