"""A5: Kraken and Tiingo fetchers against recorded-shape fixtures (AC-3.x)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import httpx
import pytest

from errors import UpstreamError
from paper.sources import NotConfigured, fetch_kraken, fetch_tiingo

D = Decimal
# Thursdays 00:00 UTC: 2026-11-12, 2026-11-19, 2026-11-26 (forming).
T1, T2, T3 = 1794441600, 1795046400, 1795651200


def _kraken_body(pair_key: str, base: str) -> dict:
    rows = [
        [T1, base, "0", "0", f"{base}5", "0", "1.0", 10],
        [T2, f"{base}1", "0", "0", f"{base}6", "0", "1.0", 10],
        [T3, f"{base}2", "0", "0", f"{base}7", "0", "1.0", 10],  # forming
    ]
    return {"error": [], "result": {pair_key: rows, "last": T2}}


def _kraken_transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        pair = req.url.params["pair"]
        assert req.url.params["interval"] == "10080"
        body = {
            "XBTUSD": _kraken_body("XXBTZUSD", "9000"),
            "ETHUSD": _kraken_body("XETHZUSD", "300"),
        }[pair]
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_kraken_drops_the_forming_bar_and_parses_decimals() -> None:
    seen: list[httpx.Request] = []
    bars = await fetch_kraken(("BTC", "ETH"), transport=_kraken_transport(seen))
    assert [b.date for b in bars["BTC"]] == ["2026-11-12", "2026-11-19"]
    assert [b.date for b in bars["ETH"]] == ["2026-11-12", "2026-11-19"]
    btc = bars["BTC"][1]
    assert btc.open == D("90001") and btc.close == D("90006")
    assert btc.adj_close == btc.close and btc.first_day == btc.date
    assert isinstance(btc.open, Decimal)


@pytest.mark.asyncio
async def test_kraken_prices_usdc_at_one_on_the_same_dates() -> None:
    bars = await fetch_kraken(
        ("BTC", "USDC"), stable=frozenset({"USDC"}), transport=_kraken_transport([])
    )
    usdc = bars["USDC"]
    assert [b.date for b in usdc] == [b.date for b in bars["BTC"]]
    assert all(b.open == b.close == b.adj_close == D("1.00") for b in usdc)


@pytest.mark.asyncio
async def test_kraken_error_list_is_upstream_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": ["EGeneral:Too many requests"]})

    with pytest.raises(UpstreamError, match="Too many requests"):
        await fetch_kraken(("BTC",), transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_kraken_empty_result_is_upstream_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": [], "result": {"last": T2}})

    with pytest.raises(UpstreamError):
        await fetch_kraken(("BTC",), transport=httpx.MockTransport(handler))


# Tiingo: Mon 2026-11-16 .. Fri 2026-11-20, then Mon 2026-11-23 (today-1).
_DAYS = ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"]


def _tiingo_rows(div_on: str | None = None) -> str:
    rows = []
    for i, d in enumerate([*_DAYS, "2026-11-23", "2026-11-24"]):
        rows.append(
            {
                "date": f"{d}T00:00:00.000Z",
                "open": 100.1 + i,
                "high": 0,
                "low": 0,
                "close": 100.6 + i,
                "adjClose": 99.6 + i,
                "divCash": 0.42 if d == div_on else 0.0,
                "splitFactor": 1.0,
            }
        )
    return json.dumps(rows)


@pytest.mark.asyncio
async def test_tiingo_sends_token_header_never_in_url() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, text=_tiingo_rows())

    bars = await fetch_tiingo(
        ("SPY",),
        key="sekrit",
        start=date(2026, 11, 1),
        today=date(2026, 11, 24),
        transport=httpx.MockTransport(handler),
    )
    req = seen[0]
    assert req.headers["Authorization"] == "Token sekrit"
    assert "sekrit" not in str(req.url)
    assert req.url.path == "/tiingo/daily/SPY/prices"
    assert req.url.params["startDate"] == "2026-11-01"
    # Only the Mon-Fri week before today is complete; 11-23 is in a live week.
    (week,) = bars["SPY"]
    assert week.date == "2026-11-20" and week.first_day == "2026-11-16"
    assert week.open == D("100.1") and week.close == D("104.6")
    assert week.adj_close == D("103.6")


@pytest.mark.asyncio
async def test_tiingo_carries_distributions_as_decimals() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_tiingo_rows(div_on="2026-11-18"))

    bars = await fetch_tiingo(
        ("AGG",),
        key="k",
        start=date(2026, 11, 1),
        today=date(2026, 11, 24),
        transport=httpx.MockTransport(handler),
    )
    (act,) = bars["AGG"][0].actions
    assert act.date == "2026-11-18" and act.div_cash == D("0.42")


@pytest.mark.asyncio
async def test_tiingo_missing_key_is_not_configured() -> None:
    with pytest.raises(NotConfigured):
        await fetch_tiingo(
            ("SPY",), key="", start=date(2026, 1, 1), today=date(2026, 11, 24)
        )


@pytest.mark.asyncio
async def test_tiingo_http_error_hides_key_and_url() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad token sekrit")

    with pytest.raises(UpstreamError) as info:
        await fetch_tiingo(
            ("SPY",),
            key="sekrit",
            start=date(2026, 1, 1),
            today=date(2026, 11, 24),
            transport=httpx.MockTransport(handler),
        )
    text = str(info.value)
    assert "sekrit" not in text and "tiingo.com" not in text and "401" in text


@pytest.mark.asyncio
async def test_tiingo_schema_mismatch_is_upstream_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"date": "2026-11-16", "price": 1}])

    with pytest.raises(UpstreamError, match="schema"):
        await fetch_tiingo(
            ("SPY",),
            key="k",
            start=date(2026, 1, 1),
            today=date(2026, 11, 24),
            transport=httpx.MockTransport(handler),
        )
