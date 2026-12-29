"""Catch-up (TR-033): sum up messages Telegram never took, once it can.

Most messages are sent once. When the machine is offline they end up in the
alert log as undelivered and nobody sees them. This job sends them as one
summary. The send is its own test of the connection: while it fails, none of
the messages in it is marked as caught up and no attempt is recorded. Failed
tries that a later message already made up for are settled before the send.
"""

import logging
import re
from datetime import datetime, timedelta
from typing import Any

from apscheduler.triggers.cron import CronTrigger

import telegram
import tenant_profile
from clock import local_label, utcnow

logger = logging.getLogger("clawrange.catchup")

SOURCE = "catch-up"
# Senders that keep a failed message and send it again themselves.
SELF_RETRYING = ("homelab_watch", "heartbeat")
# The watchdog tries again only while a stall lasts, with new minutes in the
# text each pass, so each try is a row. Its newest row says it all, and also
# tells whether it is still trying.
COLLAPSED = ("watchdog",)
# A later message from these carries what the failed one said. Alerts that fall
# out of the homelab outbox, and the watchdog's one-time report that it is
# broken itself, are not repeated: those have sources of their own. Nor is the
# heartbeat here: a digest is several messages, and one can fail alone.
CUMULATIVE = ("homelab_watch", "watchdog")

WINDOW = timedelta(days=7)
# How far back the log goes (scheduler.prune_alerts_job): older messages in it
# are counted, not listed.
LOG_KEPT = timedelta(days=30)
# Longer than two 5-minute passes, so a sender still retrying goes first.
MIN_AGE = timedelta(minutes=11)
MAX_ITEMS = 10
ITEM_CHARS = 300
SOURCE_CHARS = 60
# Written for Markdown, shown here as plain text.
_ESCAPE = re.compile(r"\\([_*`\[])")


def _next_fire(brain_db, schedule_id: str, after: datetime) -> datetime | None:
    """When the schedule fires next after ``after``; None when it cannot say."""
    import scheduler  # imports this module

    row = brain_db.get_schedule(schedule_id)
    if row is None:
        return None
    tz_name = tenant_profile.operator_timezone(fallback="UTC")
    trigger = CronTrigger(**scheduler._parse_cron(row["cron"]), timezone=tz_name)
    return trigger.get_next_fire_time(None, after)


def _rerun_delivered(brain_db, rows: list[dict[str, Any]]) -> set[int]:
    """Failed reports whose schedule ran again and got the report through.

    Only a ``catch_up: true`` schedule is run again after a failed delivery,
    with a whole new report. One delivered after the next regular fire is
    another edition and stands for nothing. A part of the new report that
    did not arrive is a row of its own.
    """
    import scheduler

    settled: set[int] = set()
    for source in scheduler.catch_up_ids() & {r["source"] for r in rows}:
        sent = [
            a["updated_at"]
            for a in brain_db.list_alerts(
                hours=LOG_KEPT.days * 24, limit=200, source=source
            )
            if a["delivered"] and a["caught_up_at"] is None
        ]
        for row in (r for r in rows if r["source"] == source):
            until = _next_fire(
                brain_db, source, datetime.fromisoformat(row["created_at"])
            )
            if until is not None and any(
                row["updated_at"] < at and datetime.fromisoformat(at) < until
                for at in sent
            ):
                settled.add(row["id"])
    return settled


def _settled_down(rows: list[dict[str, Any]], before: datetime) -> list[dict[str, Any]]:
    """The rows whose sender has stopped trying: none newer than ``before``."""
    cutoff = before.isoformat()
    trying = {r["source"] for r in rows if r["updated_at"] > cutoff}
    return [
        r
        for r in rows
        if r["updated_at"] <= cutoff
        and not (r["source"] in COLLAPSED and r["source"] in trying)
    ]


def _collapse(rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], list[int]]]:
    """Each row to show with the ids it stands for, oldest first."""
    newest = {r["source"]: r["id"] for r in rows if r["source"] in COLLAPSED}
    out = []
    for row in rows:
        if row["source"] not in COLLAPSED:
            out.append((row, [row["id"]]))
        elif row["id"] == newest[row["source"]]:
            out.append((row, [r["id"] for r in rows if r["source"] == row["source"]]))
    return out


def _line(row: dict[str, Any], tz_name: str) -> str:
    text = _ESCAPE.sub(r"\1", " ".join(row["text"].split()))
    if len(text) > ITEM_CHARS:
        text = text[: ITEM_CHARS - 1].rstrip() + "…"
    when = local_label(datetime.fromisoformat(row["created_at"]), tz_name)
    return f"- {when}, {row['source'][:SOURCE_CHARS]}: {text}"


def render(rows: list[dict[str, Any]], more: int, older: int, tz_name: str) -> str:
    head = f"Catch-up: {len(rows)} message(s) that did not reach you when first sent"
    lines = [head, *(_line(r, tz_name) for r in rows)]
    if any(line.endswith("…") for line in lines):
        lines.append("Full text in the alert log")
    if more:
        lines.append(f"({more} more follow)")
    if older:
        days = WINDOW.days
        lines.append(f"({older} older than {days} days not listed; see the alert log)")
    return "\n".join(lines)


async def catch_up(brain_db, now: datetime | None = None) -> int:
    """Send one summary of missed messages; returns how many it settled."""
    now = now or utcnow()
    brain_db.settle_superseded_alerts(CUMULATIVE)
    logged = brain_db.missed_alerts(since=now - LOG_KEPT, exclude=SELF_RETRYING)
    try:
        rerun = _rerun_delivered(brain_db, logged)
    except Exception:
        # Saying something twice beats not saying it.
        logger.exception("catch-up: could not check for reports sent again")
        rerun = set()
    if rerun:
        brain_db.mark_caught_up(sorted(rerun))
        logged = [r for r in logged if r["id"] not in rerun]
    start = (now - WINDOW).isoformat()
    missed = [r for r in logged if r["updated_at"] >= start]
    rows = _settled_down(missed, now - MIN_AGE)
    if not rows:
        return 0
    items = _collapse(rows)
    older = len(logged) - len(missed)
    tz_name = tenant_profile.operator_timezone(fallback="UTC")
    size = MAX_ITEMS
    while True:
        batch = items[:size]
        text = render(
            [row for row, _ in batch], len(items) - len(batch), older, tz_name
        )
        if size == 1 or telegram.text_units(text) <= telegram.MAX_CHARS:
            break
        size -= 1
    with telegram.alert_source(SOURCE):
        if not await telegram.notify_if_up(text):
            return 0
    ids = [i for _, covered in batch for i in covered]
    brain_db.mark_caught_up(ids)
    logger.info("catch-up: summed up %d missed message(s)", len(ids))
    return len(ids)
