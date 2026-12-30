"""Paper service (shell): fetch, align, plan and append per sleeve; review
lines for the weekly income review.

Each sleeve is isolated: an outage, a missing key or a data inconsistency
writes nothing for that sleeve and the others still run (AC-6.3). Both of
a sleeve's tracks go into one ``insert_events`` call, so the strategy and
its benchmark always register on the same bar (AC-5.3). Never trades.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from errors import UpstreamError
from paper import store
from paper.models import (
    BENCHMARK_SUFFIX,
    FILL_MODEL_VERSION,
    Bar,
    PaperConfig,
    SleeveSpec,
)
from paper.replay import align, plan
from paper.rules import months_back
from paper.sources import NotConfigured, fetch_kraken, fetch_tiingo

logger = logging.getLogger("clawrange.paper")

KrakenFetch = Callable[..., Awaitable[dict[str, list[Bar]]]]
TiingoFetch = Callable[..., Awaitable[dict[str, list[Bar]]]]

# Extra history beyond the rule's own lookback, so a data gap near the
# boundary still leaves a lookback bar (rules allow 14 days of slack).
_WINDOW_MONTHS = 2
_WINDOW_WEEKS = 4
MIN_MARKS = 4
# Oldest newest-bar a source may return, in days. A Kraken bar carries its
# first day and completes a week later, so it is up to 13 days old just
# before the next one; a Tiingo bar carries its last day (up to 8, or 11
# when a holiday Friday holds the week back until Monday's prices are out).
# The rest is slack for late publishing and holidays.
MAX_BAR_AGE_DAYS = {"kraken": 17, "tiingo": 12}
# A week stored later than any run on time could have: the sleeve was off.
_LATE_AFTER = timedelta(days=max(MAX_BAR_AGE_DAYS.values()))


def history_start(sleeve: SleeveSpec, anchor: date) -> date:
    """First date to fetch so bar ``anchor`` and later have full lookback."""
    if sleeve.rule == "dual_momentum":
        return months_back(anchor, sleeve.spec["lookback_months"] + _WINDOW_MONTHS)
    return anchor - timedelta(weeks=sleeve.spec["sma_bars"] + _WINDOW_WEEKS)


def _last_bar(events: list[dict[str, Any]]) -> str | None:
    marks = [e["bar_date"] for e in events if e["event"] == "mark"]
    return marks[-1] if marks else None


async def _run_one(
    db: Any,
    cfg: PaperConfig,
    sleeve: SleeveSpec,
    *,
    today_et: date,
    tiingo_key: str,
    kraken: KrakenFetch,
    tiingo: TiingoFetch,
) -> dict[str, Any]:
    last = _last_bar(store.events(db, sleeve.track))
    anchor = date.fromisoformat(last) if last else today_et
    if sleeve.source == "kraken":
        bars = await kraken(sleeve.universe, stable=cfg.stable_assets)
    else:
        bars = await tiingo(
            sleeve.universe,
            key=tiingo_key,
            start=history_start(sleeve, anchor),
            today=today_et,
        )
    # Read after the fetch and written without another await, so a run that
    # overlaps this one cannot store the same bars in between.
    prior = store.events(db, sleeve.track)
    prior_bh = store.events(db, sleeve.benchmark_track)
    frame = align(bars)
    newest = frame.dates[-1]
    if (today_et - date.fromisoformat(newest)).days > MAX_BAR_AGE_DAYS[sleeve.source]:
        raise UpstreamError(f"prices are stale: newest complete bar is {newest}")
    start = prior[0]["bar_date"] if prior else frame.dates[-1]
    events = plan(sleeve, cfg, frame, prior, start=start)
    events += plan(sleeve, cfg, frame, prior_bh, start=start, benchmark=True)
    # Strict: a freshly planned event that is already stored means the rebuild
    # is wrong, so none of this batch may be written.
    result = store.insert_events(db, events, strict=True)
    return {"status": "ok", "inserted": result["inserted"]}


async def run_sleeves(
    db: Any,
    cfg: PaperConfig,
    *,
    today_et: date,
    tiingo_key: str,
    kraken: KrakenFetch = fetch_kraken,
    tiingo: TiingoFetch = fetch_tiingo,
) -> dict[str, dict[str, Any]]:
    """Advance every sleeve to its newest completed bar. ``today_et`` is the
    US/Eastern date (AC-3.4). A run that comes late stores its signals late,
    so they fill later; nothing else depends on the run time (AC-6.2)."""
    out: dict[str, dict[str, Any]] = {}
    for sleeve in cfg.sleeves:
        try:
            out[sleeve.name] = await _run_one(
                db,
                cfg,
                sleeve,
                today_et=today_et,
                tiingo_key=tiingo_key,
                kraken=kraken,
                tiingo=tiingo,
            )
        except NotConfigured:
            out[sleeve.name] = {"status": "not configured", "source": sleeve.source}
        except UpstreamError as exc:
            out[sleeve.name] = {
                "status": "failed",
                "source": sleeve.source,
                "reason": str(exc),
            }
        except Exception as exc:  # isolate a bug to its sleeve, keep the rest
            logger.exception("paper: sleeve %s crashed", sleeve.name)
            out[sleeve.name] = {
                "status": "failed",
                "source": sleeve.source,
                "reason": f"{type(exc).__name__}: {exc}"[:160],
            }
    return out


def status_line(out: dict[str, dict[str, Any]]) -> str:
    """One schedule status; ``error: ...`` when any sleeve failed."""
    failed = [
        f"{n} ({r['source']}): {r['reason']}"
        for n, r in out.items()
        if r["status"] == "failed"
    ]
    parts = [
        f"{n} +{r['inserted']}" if r["status"] == "ok" else f"{n} {r['status']}"
        for n, r in out.items()
    ]
    if failed:
        return "error: " + "; ".join(failed)
    return f"ok ({', '.join(parts)})"


def chain_problem(db: Any) -> str:
    """Why the stored events cannot be trusted, or "" when the chain holds."""
    chain = store.verify_chain(db)
    if chain["ok"]:
        return ""
    return f"paper_events hash chain breaks at id {chain['broken_id']}"


def _pct(x: Decimal) -> str:
    return f"{x * 100:+.1f}%"


def _sleeve_name(track: dict[str, Any]) -> str:
    return track["track"].split("@", 1)[0]


def _caveats(events: list[dict[str, Any]], replaced_at: int | None) -> str:
    """What makes a track's line weaker evidence than it looks. ``replaced_at``
    is the id under which the sleeve's next track registered."""
    marks = [e for e in events if e["event"] == "mark"]
    late = sum(
        datetime.fromisoformat(m["entry_ts"]).date() - date.fromisoformat(m["bar_date"])
        > _LATE_AFTER
        for m in marks
    )
    notes = []
    if events[0]["payload"].get("fill_model") != FILL_MODEL_VERSION:
        notes.append("older fill rule, do not compare")
    if replaced_at and marks and marks[-1]["id"] > replaced_at:
        notes.append("resumed after another rule ran")
    if late:
        notes.append(f"{late} of {len(marks)} weeks recorded late")
    return f" ({'; '.join(notes)})" if notes else ""


def _track_line(
    db: Any, track: dict[str, Any], active: bool, replaced_at: int | None
) -> str:
    state = "active" if active else "retired"
    head = f"{_sleeve_name(track)} {state} since {track['start']}"
    evs = store.events(db, track["track"])
    caveats = _caveats(evs, replaced_at)
    marks = [e["payload"]["value_cents"] for e in evs if e["event"] == "mark"]
    if len(marks) < MIN_MARKS:
        return f"{head}: too early ({len(marks)} marks){caveats}"
    start_cents = evs[0]["payload"]["start_cash_cents"]
    ret = Decimal(marks[-1]) / start_cents - 1
    peak, drawdown = 0, Decimal(0)
    for v in marks:
        peak = max(peak, v)
        drawdown = max(drawdown, Decimal(peak - v) / peak)
    line = (
        f"{head}: value ${Decimal(marks[-1]).scaleb(-2):.2f}, return {_pct(ret)}, "
        f"max drawdown {drawdown * 100:.1f}%"
    )
    bench_track = track["track"].replace("@", f"{BENCHMARK_SUFFIX}@", 1)
    bevs = store.events(db, bench_track)
    bmarks = [e["payload"]["value_cents"] for e in bevs if e["event"] == "mark"]
    if bmarks:
        bret = Decimal(bmarks[-1]) / bevs[0]["payload"]["start_cash_cents"] - 1
        line += f", benchmark {_pct(bret)}, excess {(ret - bret) * 100:+.1f} pp"
    return line + caveats


def summary_lines(db: Any, cfg: PaperConfig | None) -> list[str]:
    """Per strategy track, active and retired: start, value, return, max
    drawdown, benchmark return and excess. Code-computed aggregates only:
    no holdings, prices or LLM numbers (AC-7.2, AC-7.3)."""
    active = {s.rule_hash for s in cfg.sleeves} if cfg else set()
    tracks = [t for t in store.tracks(db) if f"{BENCHMARK_SUFFIX}@" not in t["track"]]
    lines = []
    for i, t in enumerate(tracks):
        newer = (n["id"] for n in tracks[i + 1 :] if _sleeve_name(n) == _sleeve_name(t))
        lines.append(_track_line(db, t, t["rule_hash"] in active, next(newer, None)))
    return lines
