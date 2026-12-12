"""A4: the pure fill engine (AC-4.3, AC-5.1, AC-5.2)."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction

import pytest

from paper.fills import State, apply_corporate, mark, rebalance
from paper.models import Action

D = Decimal


def _cash(dollars: str) -> State:
    return State(cash=D(dollars), holdings={})


def test_buy_from_cash_takes_cost_on_notional() -> None:
    st, trades = rebalance(
        _cash("1000"), {"SPY": Fraction(1)}, {"SPY": D("100")}, cost_bps=10, places=6
    )
    # 10 bps on the traded notional: the buy leaves room for its own cost.
    assert st.cash >= 0
    notional = st.holdings["SPY"] * D("100")
    assert notional + notional * D("0.001") <= D("1000")
    assert st.cash < D("1.01")
    assert trades[0]["asset"] == "SPY" and D(trades[0]["qty"]) > 0


def test_unchanged_target_trades_nothing() -> None:
    st = State(cash=D("0"), holdings={"SPY": D("10")})
    st2, trades = rebalance(
        st, {"SPY": Fraction(1)}, {"SPY": D("100")}, cost_bps=10, places=6
    )
    assert trades == []
    assert st2.holdings == {"SPY": D("10")}


def test_rotation_sells_first_then_buys_with_proceeds() -> None:
    st = State(cash=D("0"), holdings={"SPY": D("10")})
    st2, trades = rebalance(
        st,
        {"AGG": Fraction(1)},
        {"SPY": D("100"), "AGG": D("50")},
        cost_bps=0,
        places=6,
    )
    assert [t["side"] for t in trades] == ["sell", "buy"]
    assert "SPY" not in st2.holdings
    assert st2.holdings["AGG"] == D("20")
    assert st2.cash == 0


def test_trades_only_the_difference_and_respects_places() -> None:
    st = State(cash=D("50"), holdings={"BTC": D("0.01")})
    st2, trades = rebalance(
        st,
        {"BTC": Fraction(1, 2), "USDC": Fraction(1, 2)},
        {"BTC": D("10000"), "USDC": D("1")},
        cost_bps=0,
        places=8,
    )
    # Value 150: BTC target 75 (0.0075) means selling 0.0025, not a round trip.
    btc = [t for t in trades if t["asset"] == "BTC"]
    assert btc == [
        {
            "asset": "BTC",
            "side": "sell",
            "qty": "0.00250000",
            "price": "10000",
            "cost": "0.00",
        }
    ]
    for q in st2.holdings.values():
        assert q == q.quantize(D("1e-8"))


def test_buys_scale_down_so_cash_never_goes_negative() -> None:
    st, _ = rebalance(
        _cash("100"),
        {"SPY": Fraction(1, 2), "AGG": Fraction(1, 2)},
        {"SPY": D("33"), "AGG": D("7")},
        cost_bps=500,
        places=6,
    )
    assert st.cash >= 0
    assert set(st.holdings) == {"SPY", "AGG"}


def test_distribution_credits_cash_at_current_quantity_then_split() -> None:
    st = State(cash=D("0"), holdings={"SPY": D("10")})
    st2, payload = apply_corporate(
        st, {"SPY": (Action(date="2026-03-20", div_cash=D("1.5"), split=D("2")),)}
    )
    assert st2.cash == D("15.00")
    assert st2.holdings["SPY"] == D("20")
    assert payload is not None and payload["items"][0]["asset"] == "SPY"


def test_corporate_action_on_unheld_asset_is_ignored() -> None:
    st = _cash("10")
    st2, payload = apply_corporate(st, {"AGG": (Action(date="d", div_cash=D("1")),)})
    assert st2 == st and payload is None


def test_mark_tracks_value_and_peak_in_cents() -> None:
    st = State(cash=D("10.004"), holdings={"SPY": D("2")})
    st, p1 = mark(st, {"SPY": D("100")})
    assert p1["value_cents"] == 21000 and p1["peak_cents"] == 21000
    st, p2 = mark(st, {"SPY": D("50")})
    assert p2["value_cents"] == 11000 and p2["peak_cents"] == 21000


def test_missing_price_for_target_asset_raises() -> None:
    with pytest.raises(KeyError):
        rebalance(_cash("10"), {"SPY": Fraction(1)}, {}, cost_bps=0, places=6)


def test_fit_buys_shares_a_shortfall_pro_rata() -> None:
    from paper.fills import _fit_buys

    wanted = {"SPY": D("60"), "AGG": D("40")}
    assert _fit_buys(wanted, D("200"), D("0")) == wanted
    fitted = _fit_buys(wanted, D("55"), D("0.1"))
    assert sum(n * D("1.1") for n in fitted.values()) <= D("55")
    assert fitted["SPY"] / fitted["AGG"] == D("1.5")
    assert _fit_buys(wanted, D("-1"), D("0")) == {"SPY": 0, "AGG": 0}


def test_rotation_into_a_low_priced_asset_is_maximal_and_fast(monkeypatch) -> None:
    """Risk-off rotation captured from a replay: at 8 places and $1.50, the
    cent rounding left after _fit_buys was ~10^5 ticks walked one by one.
    Counts _spend calls rather than timing, so CI load cannot flake it."""
    import paper.fills as fills

    real = fills._spend
    calls = [0]

    def counting(*args):
        calls[0] += 1
        return real(*args)

    monkeypatch.setattr(fills, "_spend", counting)
    st0 = State(
        cash=D("0.00"), holdings={"BTC": D("0.58242965"), "ETH": D("1.90000000")}
    )
    prices = {"BTC": D("105.5"), "ETH": D("6.5"), "USDC": D("1.5")}
    st, trades = rebalance(st0, {"USDC": Fraction(1)}, prices, cost_bps=15, places=8)
    assert calls[0] < 100  # a search, not a walk
    qty = st.holdings["USDC"]
    rate = D("0.0015")
    cash_before_buy = st.cash + real(qty, prices["USDC"], rate)
    assert st.cash >= 0
    # Maximal: one more tick would overspend the cash the sells produced.
    assert real(qty + D("1e-8"), prices["USDC"], rate) > cash_before_buy
    assert [t["side"] for t in trades] == ["sell", "sell", "buy"]


def test_a_sale_pays_its_cost_out_of_the_proceeds() -> None:
    st, trades = rebalance(
        State(cash=D("0"), holdings={"SPY": D("10")}),
        {"AGG": Fraction(1, 1000000)},
        {"SPY": D("100"), "AGG": D("50")},
        cost_bps=10,
        places=6,
    )
    sell = trades[0]
    assert (sell["side"], sell["cost"]) == ("sell", "1.00")
    bought = st.holdings.get("AGG", D("0")) * D("50")
    assert st.cash + bought <= D("999.00")  # 1000 sold, less 10 bps
    assert st.cash >= D("998.00")
