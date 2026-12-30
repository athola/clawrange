"""Pure paper core: the ``paper`` profile block, the rule hash and the
canonical JSON every event payload is stored as. No I/O.

A sleeve's ``rule_hash`` covers everything that moves its results: the
normalized sleeve spec (rule, source, universe, parameters, benchmark),
start cash, fees, slippage and the code versions below. Any change gives
a new hash, so a new track; old tracks are never rewritten (TR-023).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any

# Bump when fill or signal semantics change: a bump starts new tracks.
FILL_MODEL_VERSION = 2
RULE_ENGINE_VERSION = 1

KNOWN_PAPER_RULES = frozenset({"sma_trend", "dual_momentum"})
KNOWN_PRICE_SOURCES = frozenset({"kraken", "tiingo"})
# Kraken pair per asset. Stablecoins are not listed here: a profile names
# them in ``paper.stable_assets`` and they are priced at a fixed 1.00 (an
# assumption recorded in each register event, AC-3.2).
KRAKEN_PAIRS = {"BTC": "XBTUSD", "ETH": "ETHUSD"}
MAX_COST_BPS = 500
# Marks a benchmark's track name; reviews fold those into the sleeve's line.
BENCHMARK_SUFFIX = "-bh"

_NAME_RE = re.compile(r"[a-z0-9-]{1,32}", re.ASCII)
_TICKER_RE = re.compile(r"[A-Z]{1,5}", re.ASCII)
_FRACTION_RE = re.compile(r"\d{1,6}(?:/\d{1,6})?", re.ASCII)

_COMMON_KEYS = {"name", "rule", "source", "bar", "benchmark"}
_RULE_KEYS = {
    "sma_trend": {"signal_asset", "sma_bars", "risk_on", "risk_off"},
    "dual_momentum": {"trigger", "lookback_months", "risky", "safe", "cash"},
}
_WEIGHT_KEYS = ("risk_on", "risk_off", "benchmark")


class PaperError(ValueError):
    """A paper config or payload the store refuses; safe to show."""


def _reject_floats(obj: Any) -> Any:
    if isinstance(obj, float):
        raise PaperError("payloads must not contain a float (use Decimal or int)")
    if isinstance(obj, dict):
        return {str(k): _reject_floats(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_reject_floats(v) for v in obj]
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, Fraction):
        return f"{obj.numerator}/{obj.denominator}"
    return obj


def canonical_json(obj: Any) -> str:
    """Sorted, compact, ASCII JSON; Decimals become strings, floats refused."""
    return json.dumps(
        _reject_floats(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _parse_weights(
    value: Any, *, key: str, source: str, stable: frozenset[str]
) -> dict[str, Fraction]:
    if not isinstance(value, dict) or not value:
        raise PaperError(f"{key} must be a non-empty mapping of asset: fraction")
    out: dict[str, Fraction] = {}
    for asset, raw in value.items():
        _check_asset(asset, source=source, key=key, stable=stable)
        text = (
            str(raw) if isinstance(raw, int | str) and not isinstance(raw, bool) else ""
        )
        if not _FRACTION_RE.fullmatch(text):
            raise PaperError(f"{key}.{asset} must be a fraction like '2/3' or 1")
        try:
            weight = Fraction(text)
        except ZeroDivisionError:
            raise PaperError(f"{key}.{asset} divides by zero") from None
        if weight <= 0:
            raise PaperError(f"{key}.{asset} must be above zero")
        out[asset] = weight
    if sum(out.values()) != 1:
        raise PaperError(f"{key} weights must sum to 1 exactly")
    return out


def _check_asset(asset: Any, *, source: str, key: str, stable: frozenset[str]) -> str:
    if source == "kraken":
        known = {*KRAKEN_PAIRS, *stable}
        if not isinstance(asset, str) or asset not in known:
            raise PaperError(
                f"{key}: {asset!r} is not a kraken asset ({sorted(known)})"
            )
    elif not isinstance(asset, str) or not _TICKER_RE.fullmatch(asset):
        raise PaperError(f"{key}: {asset!r} is not a ticker like SPY")
    elif asset in stable:
        # Only the Kraken fetcher prices a stable asset at 1.00; elsewhere the
        # register event would record an assumption nothing applies.
        raise PaperError(f"{key}: stable asset {asset} needs the kraken source")
    return str(asset)


def _int_in(value: Any, lo: int, hi: int, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise PaperError(f"{key} must be a whole number from {lo} to {hi}")
    return value


@dataclass(frozen=True)
class SleeveSpec:
    name: str
    rule: str
    source: str
    spec: dict[str, Any]  # normalized: weights as Fractions
    rule_hash: str
    universe: tuple[str, ...]

    def weights(self, key: str) -> dict[str, Fraction]:
        return dict(self.spec[key])

    @property
    def track(self) -> str:
        return f"{self.name}@{self.rule_hash[:12]}"

    @property
    def benchmark_track(self) -> str:
        return f"{self.name}{BENCHMARK_SUFFIX}@{self.rule_hash[:12]}"


@dataclass(frozen=True)
class PaperConfig:
    start_cash_cents: int
    fee_bps: int
    slippage_bps: int
    sleeves: tuple[SleeveSpec, ...] = field(default_factory=tuple)
    stable_assets: frozenset[str] = frozenset()

    @property
    def cost_bps(self) -> int:
        return self.fee_bps + self.slippage_bps


def _parse_sleeve(
    raw: Any, *, globals_: dict[str, Any], stable: frozenset[str]
) -> SleeveSpec:
    if not isinstance(raw, dict):
        raise PaperError("each paper sleeve must be a mapping")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise PaperError("sleeve name must match [a-z0-9-]{1,32}")
    if name.endswith(BENCHMARK_SUFFIX):
        raise PaperError(f"{name}: {BENCHMARK_SUFFIX} is kept for benchmark tracks")
    rule = raw.get("rule")
    if not isinstance(rule, str) or rule not in KNOWN_PAPER_RULES:
        raise PaperError(f"{name}: rule must be one of {sorted(KNOWN_PAPER_RULES)}")
    source = raw.get("source")
    if not isinstance(source, str) or source not in KNOWN_PRICE_SOURCES:
        raise PaperError(f"{name}: source must be one of {sorted(KNOWN_PRICE_SOURCES)}")
    allowed = _COMMON_KEYS | _RULE_KEYS[rule]
    unknown = set(raw) - allowed
    if unknown:
        raise PaperError(f"{name}: unknown keys {sorted(map(str, unknown))}")
    missing = allowed - set(raw)
    if missing:
        raise PaperError(f"{name}: missing keys {sorted(missing)}")
    if raw["bar"] != "weekly":
        raise PaperError(f"{name}: bar must be weekly")

    spec: dict[str, Any] = {
        "name": name,
        "rule": rule,
        "source": source,
        "bar": "weekly",
    }
    for key in _WEIGHT_KEYS:
        if key in raw:
            spec[key] = _parse_weights(
                raw[key], key=f"{name}.{key}", source=source, stable=stable
            )
    if rule == "sma_trend":
        spec["signal_asset"] = _check_asset(
            raw["signal_asset"],
            source=source,
            key=f"{name}.signal_asset",
            stable=stable,
        )
        spec["sma_bars"] = _int_in(raw["sma_bars"], 2, 200, f"{name}.sma_bars")
        universe = {spec["signal_asset"], *spec["risk_on"], *spec["risk_off"]}
    else:
        if raw["trigger"] != "first_weekly_bar_of_month":
            raise PaperError(f"{name}: trigger must be first_weekly_bar_of_month")
        spec["trigger"] = raw["trigger"]
        spec["lookback_months"] = _int_in(
            raw["lookback_months"], 1, 24, f"{name}.lookback_months"
        )
        for key in ("risky", "safe", "cash"):
            spec[key] = _check_asset(
                raw[key], source=source, key=f"{name}.{key}", stable=stable
            )
        if len({spec["risky"], spec["safe"], spec["cash"]}) != 3:
            raise PaperError(f"{name}: risky, safe and cash must differ")
        universe = {spec["risky"], spec["safe"], spec["cash"]}
    universe |= set(spec["benchmark"])

    rule_hash = sha256_hex(
        canonical_json(
            {
                "sleeve": spec,
                **globals_,
                "fill_model": FILL_MODEL_VERSION,
                "rule_engine": RULE_ENGINE_VERSION,
            }
        )
    )
    return SleeveSpec(name, rule, source, spec, rule_hash, tuple(sorted(universe)))


def _parse_stable(value: Any) -> frozenset[str]:
    if not isinstance(value, list) or not all(
        isinstance(a, str) and _TICKER_RE.fullmatch(a) for a in value
    ):
        raise PaperError("paper.stable_assets must be a list of upper-case tickers")
    if traded := sorted(KRAKEN_PAIRS.keys() & set(value)):
        raise PaperError(
            f"paper.stable_assets: {', '.join(traded)} has a market price and "
            "cannot be fixed at 1.00"
        )
    return frozenset(value)


def parse_config(block: Any) -> PaperConfig | None:
    """The validated ``paper`` block, or None when the profile has none."""
    if block is None:
        return None
    if not isinstance(block, dict):
        raise PaperError("paper must be a mapping (start_cash, fee_bps, ...)")
    allowed = {"start_cash", "fee_bps", "slippage_bps", "stable_assets", "sleeves"}
    unknown = set(block) - allowed
    if unknown:
        raise PaperError(f"paper: unknown keys {sorted(map(str, unknown))}")
    start_cash = _int_in(block.get("start_cash"), 1, 10_000_000, "paper.start_cash")
    fee = _int_in(block.get("fee_bps"), 0, MAX_COST_BPS, "paper.fee_bps")
    slip = _int_in(block.get("slippage_bps"), 0, MAX_COST_BPS, "paper.slippage_bps")
    raw_sleeves = block.get("sleeves")
    if not isinstance(raw_sleeves, list) or not raw_sleeves:
        raise PaperError("paper.sleeves must be a non-empty list")
    stable = _parse_stable(block.get("stable_assets", []))
    globals_ = {
        "start_cash": start_cash,
        "fee_bps": fee,
        "slippage_bps": slip,
        "stable_assets": sorted(stable),
    }
    sleeves = tuple(
        _parse_sleeve(s, globals_=globals_, stable=stable) for s in raw_sleeves
    )
    names = [s.name for s in sleeves]
    if len(set(names)) != len(names):
        raise PaperError("paper sleeve names must be unique")
    return PaperConfig(start_cash * 100, fee, slip, sleeves, stable)


@dataclass(frozen=True)
class Action:
    """A cash distribution and/or split on one trading day."""

    date: str
    div_cash: Decimal = Decimal(0)
    split: Decimal = Decimal(1)


@dataclass(frozen=True)
class Bar:
    """A completed weekly bar. ``date`` is its label: the Kraken open date,
    or the last trading day for ETF weeks. ``first_day`` is the trading day
    whose open is ``open`` (the fill day)."""

    date: str
    first_day: str
    open: Decimal
    close: Decimal
    adj_close: Decimal
    actions: tuple[Action, ...] = ()


@dataclass(frozen=True)
class Daily:
    """One ETF trading day from the price source (raw and adjusted)."""

    date: str
    open: Decimal
    close: Decimal
    adj_close: Decimal
    div_cash: Decimal = Decimal(0)
    split: Decimal = Decimal(1)
