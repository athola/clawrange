"""The weekly income review and the daily paper sleeves.

One module because the review quotes the paper tracks. Tasks and prompts get
ledger and paper totals only, never entries. Nothing here trades.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import telegram
import tenant_profile
from errors import describe
from generators import common
from ledger import service as ledger_service
from ledger import store as ledger_store
from paper import models as paper_models
from paper import service as paper_service

logger = logging.getLogger("clawrange.generators")


INCOME_REVIEW_DESC = "[DRAFT] income: weekly strategy review"

# Neutral default; a tenant supplies its own via the profile's
# `income_review.checklist` block.
_INCOME_REVIEW_CHECKLIST = (
    "Cover: balances and P&L against the benchmarks the strategy doc "
    "defines, decisions taken this week and their results, fees paid, and "
    "proposed adjustments with cited sources (single-source claims "
    "flagged). This task is a draft for operator approval: never execute "
    "trades."
)


def _income_review_checklist(profile_name: str | None = None) -> str:
    """The profile's `income_review.checklist`, else the generic default."""
    try:
        block = tenant_profile.load_profile(profile_name).raw.get("income_review")
    except Exception as exc:
        logger.warning("income_review: profile checklist unavailable: %s", exc)
        return _INCOME_REVIEW_CHECKLIST
    text = (block or {}).get("checklist")
    return (
        text.strip()
        if isinstance(text, str) and text.strip()
        else (_INCOME_REVIEW_CHECKLIST)
    )


def _ledger_config(profile_name: str | None):
    """The profile's ledger config, or None when it has no block.

    Raises when the profile cannot be loaded: that is not "no ledger".
    """
    profile = tenant_profile.load_profile(profile_name)
    return ledger_service.LedgerConfig.from_profile(profile)


def _last_income_review_at(brain_db) -> str:
    """created_at of the newest income review that was done or is being
    worked on, "" when there is none. A cancelled or failed one reviewed
    nothing, so its entries are still to come."""
    stamps = [
        t["created_at"]
        for status in ("completed", "active")
        for t in brain_db.list_tasks(status=status)
        if (t.get("description") or "").startswith(INCOME_REVIEW_DESC)
    ]
    return max(stamps, default="")


async def income_review_generator(
    brain_db,
    profile_name: str | None = None,
    schedule_id: str | None = None,
    **kwargs,
) -> None:
    """Enqueue the weekly strategy review as a [DRAFT] task.

    Mirrors research_pulse: idempotent (skips while a review is still
    pending), enqueue-first so a Telegram outage never loses the task,
    and never acts on its own — the review is a draft the operator
    approves on Telegram. The protocol is the profile's own doc, e.g.
    config/profiles/marketing/income-strategy.md.
    """

    def record(status: str) -> None:
        common._record_status(brain_db, schedule_id, status)
        logger.info("income_review: %s", status)

    waiting = [
        t
        for t in brain_db.list_tasks(status="pending")
        if t["description"].startswith(INCOME_REVIEW_DESC)
    ]
    if waiting:
        # Skipping is right (one review at a time), but a review left
        # pending blocks every later week, so the status names its date.
        oldest = min((t.get("created_at") or "") for t in waiting)
        record(f"skipped: the review queued {oldest[:10] or '?'} is still pending")
        return

    try:
        cfg = _ledger_config(profile_name)
    except Exception as exc:
        # Queueing now would skip the ledger gate and drop its totals.
        logger.warning("income_review: profile unavailable: %s", exc)
        record(f"error: profile unavailable, no review queued: {describe(exc)[:160]}")
        return
    description = f"{INCOME_REVIEW_DESC} — {_income_review_checklist(profile_name)}"
    if cfg is not None:
        # TR-022: a review with nothing recorded is a nudge, decided here in
        # code, never an LLM draft. The task carries aggregates only.
        since = _last_income_review_at(brain_db)
        when = f"since {since[:10]}" if since else "yet"
        if ledger_store.count_since(brain_db, since) == 0:
            logger.info("income_review: no ledger entries %s, nudging", when)
            if not await telegram.notify(
                f"No ledger entries {when}. Log with /ledger add "
                "<amount> income|expense <alias> (or /ledger hours <h> <alias>)."
            ):
                logger.warning("income_review: telegram nudge failed")
                record(f"FAILED telegram nudge (no ledger entries {when})")
                return
            record(f"nudged: no ledger entries {when}")
            return
        totals = ledger_store.totals(brain_db, since=since or None)
        lines = ledger_service.totals_lines(totals, cfg.currency)
        covers = f" since {since[:10]}" if since else ", all entries"
        description += f" Ledger{covers}: " + "; ".join(lines) + "."
    paper_lines = _paper_lines(brain_db, profile_name)
    if paper_lines:
        description += (
            " Paper (simulated, never traded): " + "; ".join(paper_lines) + "."
        )

    brain_db.create_task(description, priority=2, source="schedule")
    if not await telegram.notify(
        "📋 Weekly income review queued — claim the [DRAFT] task to run it."
    ):
        logger.warning("income_review: telegram notify failed (task kept)")
        record("queued review; FAILED telegram notice (task kept)")
        return
    record("queued review")


# ─── Paper sleeves (TR-023) ─────────────────────────────────────────

PAPER_TZ = "America/New_York"  # ETF days are US trading days (AC-3.4)


def _paper_config(profile_name: str | None):
    """The profile's validated paper config, or None when it has no block.

    Raises when the profile cannot be loaded or the block is invalid: a
    track record with a hole in it must not look like "nothing to do".
    """
    raw = tenant_profile.load_profile(profile_name).raw.get("paper")
    return paper_models.parse_config(raw)


def _paper_lines(brain_db, profile_name: str | None) -> list[str]:
    """Code-computed track aggregates for the review (AC-7.2), never fatal."""
    try:
        cfg = _paper_config(profile_name)
        if cfg is None:
            return []
        lines = paper_service.summary_lines(brain_db, cfg)
        if problem := paper_service.chain_problem(brain_db):
            lines.insert(0, f"do not trust these numbers, {problem}")
        return lines
    except Exception as exc:
        logger.warning("paper: review lines unavailable: %s", exc)
        return ["unavailable, see /sched paper_sleeves"]


def _alerted_today(sched: dict | None, today) -> bool:
    if not sched or not str(sched.get("last_status") or "").startswith("error"):
        return False
    try:
        last = datetime.fromisoformat(sched["last_run"]).astimezone(ZoneInfo(PAPER_TZ))
    except (KeyError, TypeError, ValueError):
        return False
    return last.date() == today


async def paper_sleeves_generator(
    brain_db,
    profile_name: str | None = None,
    schedule_id: str = "paper_sleeves",
    **kwargs,
) -> None:
    """Advance the pre-registered paper sleeves to the newest completed bar.

    Silent on success; at most one Telegram line per day on failure
    (AC-6.4). Never trades: there is no broker key anywhere in the stack.
    """
    today = datetime.now(ZoneInfo(PAPER_TZ)).date()

    async def finish(status: str, failed: str = "") -> None:
        previous = brain_db.get_schedule(schedule_id)
        common._record_status(brain_db, schedule_id, status)
        logger.info("paper_sleeves: %s", status)
        if failed and not _alerted_today(previous, today):
            if not await telegram.notify(
                f"Paper sleeves failed: {failed}. See /sched paper_sleeves."
            ):
                logger.warning("paper_sleeves: telegram alert failed")

    try:
        cfg = _paper_config(profile_name)
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"[:160]
        await finish(f"error: paper config: {reason}", "the config is invalid")
        return
    if cfg is None:
        await finish("skipped: no paper block")
        return
    # Never append to a chain that no longer verifies (TR-023).
    if problem := paper_service.chain_problem(brain_db):
        await finish(f"error: {problem}", problem)
        return
    out = await paper_service.run_sleeves(
        brain_db,
        cfg,
        today_et=today,
        tiingo_key=os.environ.get("TIINGO_API_KEY", ""),
    )
    failed = [f"{n} ({r['source']})" for n, r in out.items() if r["status"] == "failed"]
    await finish(paper_service.status_line(out), ", ".join(failed))
