"""Helpers used by two or more generator modules: status rows, delivery
wording, project selection and safe text.

Import nothing from the other modules of this package here; they import
this one. Callers write ``common.name`` so one test patch reaches them all.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime

logger = logging.getLogger("clawrange.generators")


def _record_status(
    brain_db, schedule_id: str | None, status: str, when: datetime | None = None
) -> None:
    """Write a schedule's last_run/last_status; a failed write only warns.
    Without a schedule_id (a direct call, not a schedule) it does nothing.

    APScheduler fires bypass run_schedule_now, so generators record their
    own status; a broken status table must never abort the run.
    """
    if not schedule_id:
        return
    try:
        brain_db.update_schedule_status(
            schedule_id, (when or datetime.now(UTC)).isoformat(), status
        )
    except Exception as exc:
        logger.warning("%s: could not update schedule status: %s", schedule_id, exc)


def _tracked_projects(brain_db, slugs: list[str] | None) -> list[dict]:
    """The tracked projects, narrowed to `slugs` when any are named."""
    projects = brain_db.list_projects()
    return [p for p in projects if p["slug"] in slugs] if slugs else projects


def mark_seen_everywhere(brain_db, kind: str, post_id: str, slugs: list[str]) -> None:
    """Mark a delivered post seen for every project: marked for its owner
    alone, it comes back later under the next one that matches."""
    for slug in slugs:
        brain_db.mark_seen(kind, post_id, slug)


def _delivery_status(sent: int, total: int, counts: str) -> str:
    """Status line saying whether every Telegram message landed."""
    if sent == total:
        return f"delivered {sent}/{total} msgs ({counts})"
    return f"FAILED telegram {sent}/{total} msgs ({counts})"


def _task_text(value: object, limit: int = 160) -> str:
    """Single-line, control-free text for embedding untrusted titles in a
    task description (an agent later reads that description as instructions)."""
    text = "".join(" " if ch in "\r\n\t" else ch for ch in str(value or ""))
    text = "".join(ch for ch in text if ch.isprintable())
    text = " ".join(text.split()).replace('"', "'")
    return text if len(text) <= limit else text[: limit - 3] + "..."


_STATUS_URL_RE = re.compile(r"https?://[^\s'\"<>]+")


def _redact_urls(text: str) -> str:
    """Drop URLs from text bound for a stored schedule status.

    httpx errors embed the full request URL, and connector URLs can carry
    tokens in the query string; /sched readers must not see them.
    """
    return _STATUS_URL_RE.sub("<url>", text)
