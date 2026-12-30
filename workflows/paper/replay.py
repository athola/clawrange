"""Pure replay engine: turn completed bars plus a track's stored events into
the next events to append. No I/O.

Per bar, in order: fill-day corporate actions (pre-fill quantity, the
ex-date rule), the pending fill at the bar's open, the week's later
actions, the signal on the close, then the mark. Each bar writes at most
one event of each kind, matching ``UNIQUE(track, bar_date, event)``.

State is rebuilt only from the last ``mark`` (every processed bar has
one). A target is pending only when the signal on that last bar changed
it, so a fill always lands on the bar right after its signal (AC-4.2).
Incremental, never a recompute: a restated price never rewrites a stored
decision (TR-023). ``plan`` takes the start bar so the A10 backtest can
replay from any date with nothing stored.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any

from errors import UpstreamError
from paper.fills import State, Target, apply_corporate, mark, rebalance
from paper.models import (
    FILL_MODEL_VERSION,
    RULE_ENGINE_VERSION,
    Action,
    Bar,
    PaperConfig,
    SleeveSpec,
)
from paper.rules import Frame, needs_older_bars, signal_for

PLACES = {"kraken": 8, "tiingo": 6}


def align(bars: dict[str, list[Bar]]) -> Frame:
    """Bars for every asset on the same dates.

    Leading and trailing bars that some asset lacks are trimmed (a newer
    listing, or one source a bar behind). Any interior disagreement raises:
    silently skipping a week would make late and daily runs diverge.
    """
    if not bars or any(not bs for bs in bars.values()):
        raise UpstreamError("price source returned no bars for an asset")
    lo = max(bs[0].date for bs in bars.values())
    hi = min(bs[-1].date for bs in bars.values())
    trimmed = {a: [b for b in bs if lo <= b.date <= hi] for a, bs in bars.items()}
    dates = [b.date for b in next(iter(trimmed.values()))]
    for asset, bs in trimmed.items():
        if [b.date for b in bs] != dates:
            raise UpstreamError(f"{asset}: bar dates disagree with the other assets")
    if not dates:
        raise UpstreamError("assets share no bar dates")
    return Frame(dates, trimmed)


def _cents(cash: Decimal) -> int:
    scaled = cash * 100
    if scaled != scaled.to_integral_value():
        raise ValueError(f"cash {cash} is not whole cents")
    return int(scaled)


def _target(raw: dict[str, str] | None) -> Target | None:
    return None if raw is None else {a: Fraction(w) for a, w in raw.items()}


def _rebuild(
    prior: list[dict[str, Any]],
) -> tuple[State, Target | None, Target | None, str]:
    """(state, filled target, pending target, last processed bar date)."""
    marks = [e for e in prior if e["event"] == "mark"]
    if not marks:
        raise ValueError("a registered track has no mark")
    last = marks[-1]
    p = last["payload"]
    state = State(
        cash=Decimal(p["cash_cents"]).scaleb(-2),
        holdings={a: Decimal(q) for a, q in p["holdings"].items()},
        peak_cents=p["peak_cents"],
    )
    pending = None
    for e in prior:
        if (
            e["event"] == "signal"
            and e["bar_date"] == last["bar_date"]
            and e["payload"]["changes"]
        ):
            pending = _target(e["payload"]["target"])
    return state, _target(p["filled"]), pending, last["bar_date"]


def _register(
    sleeve: SleeveSpec, cfg: PaperConfig, benchmark: bool, history_from: str
) -> dict:
    stable = sorted(a for a in sleeve.universe if a in cfg.stable_assets)
    return {
        "spec": sleeve.spec,
        "benchmark_track": benchmark,
        "start_cash_cents": cfg.start_cash_cents,
        "fee_bps": cfg.fee_bps,
        "slippage_bps": cfg.slippage_bps,
        "fill_model": FILL_MODEL_VERSION,
        "rule_engine": RULE_ENGINE_VERSION,
        "history_from": history_from,
        "assumptions": [f"{a} priced at 1.00" for a in stable],
    }


def _keep_stored_label(frame: Frame, last: str) -> Frame:
    """``frame`` with the last processed week under the date it is stored as.

    A week stored under Thursday (its Friday prices were still missing) comes
    back labelled Friday. The stored events stand, so the week keeps their
    date and the next one follows it.
    """
    if last in frame.dates:
        return frame
    for i, day in enumerate(frame.dates):
        if all(bs[i].first_day <= last < day for bs in frame.bars.values()):
            return Frame([*frame.dates[:i], last, *frame.dates[i + 1 :]], frame.bars)
    return frame


def _history_cut(frame: Frame, prior: list[dict[str, Any]]) -> bool:
    """Whether a stored track once had older bars than ``frame`` holds.

    A track in warm-up has not: its asset is that new. Tracks registered
    before ``history_from`` was stored show it by an earlier signal, or by
    starting before the frame does.
    """
    first = prior[0]
    known = first["payload"].get("history_from", first["bar_date"])
    return frame.dates[0] > known or any(e["event"] == "signal" for e in prior)


def _split_actions(
    frame: Frame, i: int
) -> tuple[dict[str, tuple[Action, ...]], dict[str, tuple[Action, ...]]]:
    pre: dict[str, tuple[Action, ...]] = {}
    post: dict[str, tuple[Action, ...]] = {}
    for asset, bs in frame.bars.items():
        bar = bs[i]
        pre[asset] = tuple(a for a in bar.actions if a.date == bar.first_day)
        post[asset] = tuple(a for a in bar.actions if a.date != bar.first_day)
    return pre, post


@dataclass
class _Track:
    """One track's replay: its fixed inputs, what each bar updates, and the
    events so far."""

    sleeve: SleeveSpec
    cfg: PaperConfig
    benchmark: bool
    frame: Frame
    first: int  # index of the first bar to process
    state: State
    filled: Target | None = None
    pending: Target | None = None
    registering: bool = False
    history_cut: bool = False
    # Distributions and splits of the last processed week which were not out yet.
    late: dict[str, tuple[Action, ...]] = field(default_factory=dict)
    out: list[dict[str, Any]] = field(default_factory=list)

    def emit(self, bar_date: str, event: str, payload: dict[str, Any]) -> None:
        sleeve = self.sleeve
        self.out.append(
            {
                "track": sleeve.benchmark_track if self.benchmark else sleeve.track,
                "rule_hash": sleeve.rule_hash,
                "bar_date": bar_date,
                "event": event,
                "payload": payload,
            }
        )


def plan(
    sleeve: SleeveSpec,
    cfg: PaperConfig,
    frame: Frame,
    prior: list[dict[str, Any]],
    *,
    start: str | None = None,
    benchmark: bool = False,
) -> list[dict[str, Any]]:
    """The events to append for one track. ``prior`` is the track's stored
    events (``store.events``); ``start`` is used only when it is empty."""
    if prior:
        track = _resume(sleeve, cfg, frame, prior, benchmark)
    else:
        track = _open(sleeve, cfg, frame, start, benchmark)
    if track is None:
        return []  # the source is behind what is stored; nothing to add
    for i in range(track.first, len(track.frame.dates)):
        _replay_bar(track, i)
    return track.out


def _open(
    sleeve: SleeveSpec,
    cfg: PaperConfig,
    frame: Frame,
    start: str | None,
    benchmark: bool,
) -> _Track:
    """A new track, registered on its start bar."""
    if start is None or start not in frame.dates:
        raise ValueError("a new track needs a start that is a frame date")
    track = _Track(
        sleeve=sleeve,
        cfg=cfg,
        benchmark=benchmark,
        frame=frame,
        first=frame.dates.index(start),
        state=State(cash=Decimal(cfg.start_cash_cents).scaleb(-2)),
        registering=True,
    )
    track.emit(start, "register", _register(sleeve, cfg, benchmark, frame.dates[0]))
    return track


def _resume(
    sleeve: SleeveSpec,
    cfg: PaperConfig,
    frame: Frame,
    prior: list[dict[str, Any]],
    benchmark: bool,
) -> _Track | None:
    """A stored track, ready for the bar after its last one. None when the
    frame ends before that bar."""
    state, filled, pending, last = _rebuild(prior)
    frame = _keep_stored_label(frame, last)
    if last > frame.dates[-1]:
        return None
    if last not in frame.dates:
        # Without the last processed bar we cannot prove no week is skipped.
        raise UpstreamError(f"price history no longer reaches {last}")
    first = frame.dates.index(last) + 1
    history_cut = not benchmark and _history_cut(frame, prior)
    late = {
        a: tuple(act for act in bs[first - 1].actions if act.date > last)
        for a, bs in frame.bars.items()
    }
    for asset, bs in frame.bars.items():
        for bar in bs[first:]:
            if bar.first_day <= last:
                raise UpstreamError(
                    f"{asset}: bar {bar.date} overlaps the processed week {last}"
                )
    return _Track(
        sleeve=sleeve,
        cfg=cfg,
        benchmark=benchmark,
        frame=frame,
        first=first,
        state=state,
        filled=filled,
        pending=pending,
        history_cut=history_cut,
        late=late,
    )


def _replay_bar(track: _Track, i: int) -> None:
    """Process bar ``i`` in the module's order and emit its events."""
    sleeve, frame = track.sleeve, track.frame
    day = frame.dates[i]
    if track.history_cut and needs_older_bars(sleeve, frame, i):
        # Stored as a plain week, the decision would never be made.
        raise UpstreamError(
            f"price history starts {frame.dates[0]}, too late to decide on {day}"
        )
    pre, post = _split_actions(frame, i)
    if i == track.first:
        pre = {a: track.late.get(a, ()) + acts for a, acts in pre.items()}
    items: list[dict[str, Any]] = []

    track.state, paid = apply_corporate(track.state, pre)
    items += [{**it, "phase": "pre_fill"} for it in (paid or {}).get("items", [])]
    if track.pending is not None:
        _fill(track, i, track.pending)
    track.state, paid = apply_corporate(track.state, post)
    items += [{**it, "phase": "post_fill"} for it in (paid or {}).get("items", [])]
    if items:
        track.emit(day, "distribution", {"items": items})

    registering = track.registering and i == track.first
    sig = _signal(sleeve, frame, i, track.benchmark, registering=registering)
    if sig is not None:
        target, inputs = sig
        changes = target != track.filled
        track.emit(
            day, "signal", {"target": target, "inputs": inputs, "changes": changes}
        )
        track.pending = target if changes else None

    closes = {a: bs[i].close for a, bs in frame.bars.items()}
    track.state, marked = mark(track.state, closes)
    track.emit(
        day,
        "mark",
        {
            **marked,
            "cash_cents": _cents(track.state.cash),
            "holdings": dict(sorted(track.state.holdings.items())),
            "filled": track.filled,
        },
    )


def _fill(track: _Track, i: int, target: Target) -> None:
    """Rebalance to the pending ``target`` at bar ``i``'s open."""
    frame = track.frame
    opens = {a: bs[i].open for a, bs in frame.bars.items()}
    track.state, trades = rebalance(
        track.state,
        target,
        opens,
        cost_bps=track.cfg.cost_bps,
        places=PLACES[track.sleeve.source],
    )
    if trades:
        track.emit(
            frame.dates[i],
            "fill",
            {
                "signal_date": frame.dates[i - 1],
                "price_day": next(iter(frame.bars.values()))[i].first_day,
                "target": target,
                "trades": trades,
            },
        )
    track.filled, track.pending = target, None


def _signal(
    sleeve: SleeveSpec, frame: Frame, i: int, benchmark: bool, *, registering: bool
) -> tuple[Target, dict[str, Any]] | None:
    if not benchmark:
        return signal_for(sleeve, frame, i)
    if registering:  # buy-and-hold: one target, set at registration
        return sleeve.weights("benchmark"), {
            "rule": "benchmark",
            "date": frame.dates[i],
        }
    return None
