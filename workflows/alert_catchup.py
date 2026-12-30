"""Catch-up (TR-033): sum up messages Telegram never took, once it can.

Most messages are sent once. When the machine is offline they end up in the
alert log as undelivered and nobody sees them. This job sends them as one
summary. The send is its own test of the connection: while it fails, nothing
changes and nothing is recorded.
"""

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import telegram
import tenant_profile
from clock import local_label

logger = logging.getLogger("clawrange.catchup")

SOURCE = "catch-up"
# Senders that keep a failed message and send it again themselves.
SELF_RETRYING = ("homelab_watch", "heartbeat")
# The watchdog tries again only while a stall lasts, with new minutes in the
# text each pass. Its newest row says it all.
COLLAPSED = ("watchdog",)
# A later message from these carries what the failed one said. Not so for the
# heartbeat: a digest is several messages, and one can fail alone.
CUMULATIVE = ("homelab_watch", "watchdog")

WINDOW = timedelta(days=7)
# Longer than two 5-minute passes, so a sender still retrying goes first.
MIN_AGE = timedelta(minutes=11)
MAX_ITEMS = 10
ITEM_CHARS = 300
# Written for Markdown, shown here as plain text.
_ESCAPE = re.compile(r"\\([_*`\[])")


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
    return f"- {when}, {row['source']}: {text}"


def render(rows: list[dict[str, Any]], more: int, tz_name: str) -> str:
    head = f"Catch-up: {len(rows)} message(s) that did not reach you when first sent"
    lines = [head, *(_line(r, tz_name) for r in rows)]
    if more:
        lines.append(f"({more} more follow)")
    return "\n".join(lines)


async def catch_up(brain_db, now: datetime | None = None) -> int:
    """Send one summary of missed messages; returns how many it settled."""
    now = now or datetime.now(UTC)
    brain_db.settle_superseded_alerts(CUMULATIVE)
    rows = brain_db.missed_alerts(
        since=now - WINDOW, before=now - MIN_AGE, exclude=SELF_RETRYING
    )
    if not rows:
        return 0
    items = _collapse(rows)
    batch = items[:MAX_ITEMS]
    text = render(
        [row for row, _ in batch],
        len(items) - len(batch),
        tenant_profile.operator_timezone(fallback="UTC"),
    )
    with telegram.alert_source(SOURCE):
        if not await telegram.notify_if_up(text):
            return 0
    ids = [i for _, covered in batch for i in covered]
    brain_db.mark_caught_up(ids)
    logger.info("catch-up: summed up %d missed message(s)", len(ids))
    return len(ids)
