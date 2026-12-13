"""Price fetchers (shell): completed bars only, ``Decimal`` throughout.

Each fetcher returns ``{asset: [Bar, ...]}`` or raises ``UpstreamError``
with a short reason that never holds a URL or the API key (AC-3.3). JSON
numbers are parsed straight to ``Decimal`` so no float ever exists.

- Kraken public OHLC, ``interval=10080``: weekly bars open Thursday 00:00
  UTC, the last array entry is the forming bar, and ``result.last`` is the
  newest committed bar's timestamp (verified live 2026-11-29). Bars after
  ``last`` are dropped (AC-3.1). Profile-declared stable assets are
  priced at a fixed 1.00 (AC-3.2).
- Tiingo EOD, ``Authorization: Token <key>`` (verified from
  tiingo.com/documentation/general/connecting, 2026-11-29). Free-tier
  limits are not on the docs pages: unverified. A sleeve makes one
  request per ticker per run.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from errors import UpstreamError
from paper.models import KRAKEN_PAIRS, Bar, Daily
from paper.rules import weekly_from_daily

TIMEOUT = httpx.Timeout(15.0)
KRAKEN_URL = "https://api.kraken.com/0/public/OHLC"
TIINGO_URL = "https://api.tiingo.com/tiingo/daily/{ticker}/prices"
_ONE = Decimal("1.00")


class NotConfigured(UpstreamError):
    """The source needs a key that is not set (AC-3.5)."""


def _reason(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.ConnectError):
        return "connection failed"
    if isinstance(exc, ValueError):
        return "response was not valid JSON"
    return f"request failed ({type(exc).__name__})"


async def _get(
    url: str,
    *,
    params: dict[str, str],
    headers: dict[str, str] | None,
    transport: httpx.AsyncBaseTransport | None,
) -> Any:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:
            resp = await client.get(url, params=params, headers=headers)
            resp.raise_for_status()
            return json.loads(resp.text, parse_float=Decimal)
    except (httpx.HTTPError, ValueError) as exc:
        raise UpstreamError(_reason(exc)) from None


def _dec(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | str | Decimal):
        raise UpstreamError("price source schema mismatch")
    try:
        return Decimal(value)
    except InvalidOperation:
        raise UpstreamError("price source schema mismatch") from None


def _kraken_bars(body: Any) -> list[Bar]:
    if not isinstance(body, dict):
        raise UpstreamError("Kraken schema mismatch")
    if body.get("error"):
        raise UpstreamError(f"Kraken: {'; '.join(map(str, body['error']))[:120]}")
    result = body.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("last"), int):
        raise UpstreamError("Kraken schema mismatch")
    series = [v for k, v in result.items() if k != "last"]
    if len(series) != 1 or not isinstance(series[0], list) or not series[0]:
        raise UpstreamError("Kraken returned no bars")
    bars = []
    for row in series[0]:
        if not isinstance(row, list) or len(row) < 5 or not isinstance(row[0], int):
            raise UpstreamError("Kraken schema mismatch")
        if row[0] > result["last"]:
            continue  # the forming bar never reaches a signal
        day = datetime.fromtimestamp(row[0], UTC).date().isoformat()
        close = _dec(row[4])
        bars.append(Bar(day, day, _dec(row[1]), close, close))
    if not bars:
        raise UpstreamError("Kraken returned no completed bars")
    return bars


async def fetch_kraken(
    assets: Iterable[str],
    *,
    stable: frozenset[str] = frozenset(),
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, list[Bar]]:
    wanted = tuple(assets)
    out: dict[str, list[Bar]] = {}
    for asset in wanted:
        if asset in stable:
            continue
        body = await _get(
            KRAKEN_URL,
            params={"pair": KRAKEN_PAIRS[asset], "interval": "10080"},
            headers=None,
            transport=transport,
        )
        out[asset] = _kraken_bars(body)
    pegged = [a for a in wanted if a in stable]
    if pegged:
        if not out:
            raise UpstreamError("a stable-only universe has no price dates")
        dates = next(iter(out.values()))
        for asset in pegged:
            out[asset] = [Bar(b.date, b.first_day, _ONE, _ONE, _ONE) for b in dates]
    return out


def _tiingo_daily(body: Any) -> list[Daily]:
    if not isinstance(body, list) or not body:
        raise UpstreamError("Tiingo returned no rows")
    rows = []
    for rec in body:
        if not isinstance(rec, dict) or not isinstance(rec.get("date"), str):
            raise UpstreamError("Tiingo schema mismatch")
        try:
            day = date.fromisoformat(rec["date"][:10]).isoformat()
            rows.append(
                Daily(
                    date=day,
                    open=_dec(rec["open"]),
                    close=_dec(rec["close"]),
                    adj_close=_dec(rec["adjClose"]),
                    div_cash=_dec(rec.get("divCash", 0)),
                    split=_dec(rec.get("splitFactor", 1)),
                )
            )
        except (KeyError, ValueError):
            raise UpstreamError("Tiingo schema mismatch") from None
    return rows


async def fetch_tiingo(
    tickers: Iterable[str],
    *,
    key: str,
    start: date,
    today: date,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, list[Bar]]:
    """Weekly bars per ticker from daily rows ``start``..yesterday (US/Eastern
    ``today`` is passed in by the caller, AC-3.4)."""
    if not key:
        raise NotConfigured("TIINGO_API_KEY not configured")
    out: dict[str, list[Bar]] = {}
    for ticker in tickers:
        body = await _get(
            TIINGO_URL.format(ticker=ticker),
            params={"startDate": start.isoformat()},
            headers={"Authorization": f"Token {key}"},
            transport=transport,
        )
        out[ticker] = weekly_from_daily(_tiingo_daily(body), today=today)
    return out
