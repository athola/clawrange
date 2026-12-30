"""Pure fill engine: rebalance to target weights, corporate actions, marks.

Money is ``Decimal`` dollars, rounded to cents at every cash movement.
Costs (``fee_bps + slippage_bps`` on traded notional) round up and sale
proceeds round down, so rounding never flatters the record. Quantities
round down to ``places`` (8 for crypto, 6 for ETFs, AC-4.3). No I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from fractions import Fraction
from typing import Any

from paper.models import Action

Target = dict[str, Fraction]
_CENT = Decimal("0.01")


@dataclass(frozen=True)
class State:
    cash: Decimal
    holdings: dict[str, Decimal] = field(default_factory=dict)
    peak_cents: int = 0


def _cost(notional: Decimal, rate: Decimal) -> Decimal:
    return (notional * rate).quantize(_CENT, rounding=ROUND_CEILING)


def _down(x: Decimal, places: int) -> Decimal:
    return x.quantize(Decimal(1).scaleb(-places), rounding=ROUND_FLOOR)


def _value(state: State, prices: dict[str, Decimal]) -> Decimal:
    return state.cash + sum(
        (q * prices[a] for a, q in state.holdings.items()), Decimal(0)
    )


def _goal_qty(value: Decimal, weight: Fraction, price: Decimal, places: int) -> Decimal:
    dollars = value * Decimal(weight.numerator) / Decimal(weight.denominator)
    return _down(dollars / price, places)


def _fit_buys(
    wanted: dict[str, Decimal], cash: Decimal, cost_rate: Decimal
) -> dict[str, Decimal]:
    """Decide how much of each wanted buy (dollar notional) to place when
    ``cash`` cannot cover every buy plus its cost (``notional * cost_rate``).

    ``wanted`` is in asset order. The result maps the same assets to the
    notional to actually buy, each between 0 and its wanted amount, with
    ``sum(n * (1 + cost_rate)) <= cash``. When cash is enough, return
    ``wanted`` unchanged. Cent rounding is handled by the caller.
    """
    # Pro-rata (default, 2026-11-29): every buy shrinks by the same factor,
    # so filled weights keep the target's proportions. Changing this policy
    # after a track registers needs a FILL_MODEL_VERSION bump.
    needed = sum(wanted.values(), Decimal(0)) * (1 + cost_rate)
    if needed <= cash:
        return dict(wanted)
    scale = max(cash, Decimal(0)) / needed
    return {a: n * scale for a, n in wanted.items()}


def rebalance(
    state: State,
    target: Target,
    prices: dict[str, Decimal],
    *,
    cost_bps: int,
    places: int,
) -> tuple[State, list[dict[str, Any]]]:
    """Trade only the difference to ``target`` at ``prices`` (the fill bar's
    raw open). Sells run first so their proceeds fund the buys."""
    rate = Decimal(cost_bps) / Decimal(10000)
    # Sorted: the buys share the last cents in this order, and a target read
    # back from the store has lost the profile's own.
    assets = sorted({*target, *state.holdings})
    value = _value(state, prices)
    goal = {
        a: _goal_qty(value, target.get(a, Fraction(0)), prices[a], places)
        for a in assets
    }
    cash = state.cash
    held = dict(state.holdings)
    trades: list[dict[str, Any]] = []

    for a in assets:
        diff = goal[a] - held.get(a, Decimal(0))
        if diff < 0:
            qty = -diff
            gross = (qty * prices[a]).quantize(_CENT, rounding=ROUND_FLOOR)
            cost = _cost(qty * prices[a], rate)
            cash += gross - cost
            held[a] = held[a] - qty
            trades.append(_trade(a, "sell", qty, prices[a], cost, places))

    wanted = {
        a: (goal[a] - held.get(a, Decimal(0))) * prices[a]
        for a in assets
        if goal[a] > held.get(a, Decimal(0))
    }
    if wanted:
        fitted = _fit_buys(wanted, cash, rate)
        for a, notional in fitted.items():
            qty = _affordable(
                _down(min(notional, wanted[a]) / prices[a], places),
                prices[a],
                rate,
                cash,
                places,
            )
            if qty <= 0:
                continue
            cash -= _spend(qty, prices[a], rate)
            held[a] = held.get(a, Decimal(0)) + qty
            trades.append(
                _trade(a, "buy", qty, prices[a], _cost(qty * prices[a], rate), places)
            )

    held = {a: q for a, q in held.items() if q > 0}
    return replace(state, cash=cash, holdings=held), trades


def _spend(qty: Decimal, price: Decimal, rate: Decimal) -> Decimal:
    gross = (qty * price).quantize(_CENT, rounding=ROUND_CEILING)
    return gross + _cost(qty * price, rate)


def _affordable(
    qty: Decimal, price: Decimal, rate: Decimal, cash: Decimal, places: int
) -> Decimal:
    """The largest quantity <= ``qty`` (in ticks of ``places``) whose spend
    fits ``cash``. Cent rounding can overshoot by many ticks at a low price
    (a cent of a $1 asset is 10^6 ticks), so search instead of stepping;
    ``_spend`` is monotone in quantity."""
    if qty <= 0 or _spend(qty, price, rate) <= cash:
        return qty
    tick = Decimal(1).scaleb(-places)
    lo, hi = 0, int(qty / tick)  # lo always fits, hi never does
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if _spend(mid * tick, price, rate) <= cash:
            lo = mid
        else:
            hi = mid
    return lo * tick


def _trade(
    asset: str, side: str, qty: Decimal, price: Decimal, cost: Decimal, places: int
) -> dict[str, Any]:
    return {
        "asset": asset,
        "side": side,
        "qty": str(qty.quantize(Decimal(1).scaleb(-places))),
        "price": str(price),
        "cost": str(cost),
    }


def apply_corporate(
    state: State, actions: dict[str, tuple[Action, ...]]
) -> tuple[State, dict[str, Any] | None]:
    """Credit distributions at the current (ex-date) quantity, then apply
    splits. Cash stays cash until the next rebalance (AC-5.1)."""
    cash = state.cash
    held = dict(state.holdings)
    items: list[dict[str, Any]] = []
    for asset, acts in actions.items():
        for act in acts:
            qty = held.get(asset)
            if not qty:
                continue
            credit = (qty * act.div_cash).quantize(_CENT, rounding=ROUND_FLOOR)
            cash += credit
            held[asset] = qty * act.split
            items.append(
                {
                    "asset": asset,
                    "date": act.date,
                    "qty": str(qty),
                    "div_cash": str(act.div_cash),
                    "credit": str(credit),
                    "split": str(act.split),
                }
            )
    if not items:
        return state, None
    return replace(state, cash=cash, holdings=held), {"items": items}


def mark(state: State, closes: dict[str, Decimal]) -> tuple[State, dict[str, Any]]:
    """Value the sleeve at ``closes``; keep the peak for drawdown (AC-5.2)."""
    value = _value(state, closes)
    cents = int((value * 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
    peak = max(state.peak_cents, cents)
    payload = {
        "closes": {a: str(closes[a]) for a in sorted(state.holdings)},
        "value_cents": cents,
        "peak_cents": peak,
    }
    return replace(state, peak_cents=peak), payload
