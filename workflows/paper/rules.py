"""Pure signal rules: weekly bars from daily rows, ``sma_trend`` and
``dual_momentum``. No I/O.

``signal_for(sleeve, frame, i)`` reads bars ``0..i`` only, never a later
one (AC-4.2), and returns ``(target_weights, inputs)`` or None when the
rule does not fire on bar ``i`` (warm-up, or not a trigger bar). The
inputs are stored on the signal event, so a later restatement of
adjusted prices cannot silently change a past decision (AC-4.1).
"""

from __future__ import annotations

import calendar
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

from paper.models import Action, Bar, Daily, SleeveSpec

# A lookback bar more than this far before the target date means a data gap.
_LOOKBACK_SLACK_DAYS = 14

Target = dict[str, Fraction]


@dataclass(frozen=True)
class Frame:
    """Bars for a sleeve's universe aligned on common dates."""

    dates: list[str]
    bars: dict[str, list[Bar]]


def weekly_from_daily(rows: Iterable[Daily], *, today: date) -> list[Bar]:
    """Monday-to-Friday weeks, labelled by their last trading day.

    Rows dated ``today`` or later are dropped (the day may not be final). A
    week counts only once its Friday is before ``today``, so a holiday-short
    week still completes. The newest week also needs its Friday row or a
    later week's: without one, a holiday and prices published late look the
    same, and a week stored under Thursday cannot be relabelled afterwards.
    """
    weeks: dict[tuple[int, int], list[Daily]] = {}
    for row in sorted(rows, key=lambda r: r.date):
        day = date.fromisoformat(row.date)
        if day >= today:
            continue
        iso = day.isocalendar()
        weeks.setdefault((iso.year, iso.week), []).append(row)
    bars = []
    newest = max(weeks, default=None)
    for week, days in weeks.items():
        last = date.fromisoformat(days[-1].date)
        friday = last + timedelta(days=4 - last.weekday())
        if friday >= today or (week == newest and last < friday):
            continue
        bars.append(
            Bar(
                date=days[-1].date,
                first_day=days[0].date,
                open=days[0].open,
                close=days[-1].close,
                adj_close=days[-1].adj_close,
                actions=tuple(
                    Action(d.date, d.div_cash, d.split)
                    for d in days
                    if d.div_cash != 0 or d.split != 1
                ),
            )
        )
    return bars


def months_back(day: date, months: int) -> date:
    """Same day ``months`` earlier, clamped to the end of a shorter month."""
    total = day.year * 12 + day.month - 1 - months
    year, month = divmod(total, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _sma_trend(sleeve: SleeveSpec, frame: Frame, i: int) -> tuple[Target, dict] | None:
    n = sleeve.spec["sma_bars"]
    if i + 1 < n:
        return None
    window = frame.bars[sleeve.spec["signal_asset"]][i - n + 1 : i + 1]
    # Adjusted: a split must not read as a crash. Kraken bars carry the same
    # value in both fields.
    closes = [b.adj_close for b in window]
    sma = sum(closes, Decimal(0)) / n
    close = closes[-1]
    key = "risk_on" if close > sma else "risk_off"
    inputs = {
        "rule": "sma_trend",
        "date": frame.dates[i],
        "close": close,
        "sma": sma,
        "closes": closes,
        "regime": key,
    }
    return sleeve.weights(key), inputs


def _first_of_month(frame: Frame, i: int) -> bool:
    return i > 0 and frame.dates[i][:7] != frame.dates[i - 1][:7]


def _dual_momentum(
    sleeve: SleeveSpec, frame: Frame, i: int
) -> tuple[Target, dict] | None:
    if not _first_of_month(frame, i):
        return None
    today = date.fromisoformat(frame.dates[i])
    target_day = months_back(today, sleeve.spec["lookback_months"])
    j = next(
        (
            k
            for k in range(i, -1, -1)
            if date.fromisoformat(frame.dates[k]) <= target_day
        ),
        None,
    )
    if j is None:
        return None
    if (target_day - date.fromisoformat(frame.dates[j])).days > _LOOKBACK_SLACK_DAYS:
        return None
    spec = sleeve.spec
    returns = {
        a: frame.bars[a][i].adj_close / frame.bars[a][j].adj_close - 1
        for a in (spec["risky"], spec["safe"], spec["cash"])
    }
    cash_ret = returns[spec["cash"]]
    if returns[spec["risky"]] > cash_ret:
        pick = spec["risky"]
    elif returns[spec["safe"]] > cash_ret:
        pick = spec["safe"]
    else:
        pick = spec["cash"]
    inputs: dict[str, Any] = {
        "rule": "dual_momentum",
        "date": frame.dates[i],
        "lookback_date": frame.dates[j],
        "adj_closes": {
            a: [frame.bars[a][j].adj_close, frame.bars[a][i].adj_close] for a in returns
        },
        "returns": returns,
        "pick": pick,
    }
    return {pick: Fraction(1)}, inputs


_RULES = {"sma_trend": _sma_trend, "dual_momentum": _dual_momentum}


def signal_for(sleeve: SleeveSpec, frame: Frame, i: int) -> tuple[Target, dict] | None:
    """The rule's target on bar ``i``'s close, from bars ``0..i`` only."""
    view = Frame(frame.dates[: i + 1], {a: bs[: i + 1] for a, bs in frame.bars.items()})
    return _RULES[sleeve.rule](sleeve, view, i)


def needs_older_bars(sleeve: SleeveSpec, frame: Frame, i: int) -> bool:
    """Whether bar ``i`` calls for a decision that ``frame`` starts too late
    for: warm-up, or a source that cut its history short."""
    if sleeve.rule == "sma_trend":
        return i + 1 < sleeve.spec["sma_bars"]
    day = date.fromisoformat(frame.dates[i])
    reach = months_back(day, sleeve.spec["lookback_months"])
    return _first_of_month(frame, i) and date.fromisoformat(frame.dates[0]) > reach
