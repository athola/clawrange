"""The research pulse: queue a tome research task when research goes stale.

Not the top-level ``research`` module, which runs the research itself.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from brain_db import project_list
from generators import common

logger = logging.getLogger("clawrange.generators")


def _hours_since(iso_ts: str | None) -> float:
    """Hours elapsed since an ISO-8601 timestamp (``inf`` if missing/bad)."""
    if not iso_ts:
        return float("inf")
    try:
        ts = datetime.fromisoformat(iso_ts)
    except ValueError:
        return float("inf")
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return (datetime.now(UTC) - ts).total_seconds() / 3600.0


async def research_pulse_generator(
    brain_db,
    topics: list[str] | None = None,
    stale_hours: int = 24,
    schedule_id: str | None = None,
    **kwargs,
) -> None:
    """Queue a heavy-research task when research has gone stale.

    Records its outcome on ``schedule_id``'s row: APScheduler fires bypass
    run_schedule_now, so without this /sched shows the last manual run.

    Research only runs via ``POST /research`` or the tome bridge; the
    restricted LLM personas have no tool that can issue a POST, so a
    research task queued for the agent hits a dead end. This generator
    closes that gap from the scheduler's Python process (no LLM needed):
    when no research session has run within ``stale_hours`` it enqueues a
    ``research:tome: <topic>`` task. ``scripts/tome_bridge.py`` already
    matches that prefix, runs it through the local ``/tome:research``
    session, and posts results back -- no agent POST capability required.

    Topic selection: an explicit ``topics`` list (from the schedule's
    kwargs) wins; otherwise the tracked projects' topic hints are used.
    Topics with a pending or active task are skipped; of the rest, the one
    queued least recently (any status, never-queued first) is chosen, so
    the whole list rotates and no topic is double-queued.
    Never auto-posts -- it only enqueues a research task for review.
    """
    status = _research_pulse(brain_db, topics, stale_hours)
    common._record_status(brain_db, schedule_id, status)
    logger.info("research_pulse: %s", status)


def _research_pulse(brain_db, topics: list[str] | None, stale_hours: int) -> str:
    """research_pulse_generator's body; returns the schedule status."""
    recent = brain_db.list_research_sessions(limit=1)
    if recent and _hours_since(recent[0].get("created_at")) < stale_hours:
        return "skipped: research is fresh"

    candidates: list[str] = [t.strip() for t in (topics or []) if t and t.strip()]
    if not candidates:
        for project in brain_db.list_projects():
            for topic in project_list(project, "topics"):
                if topic and topic.strip():
                    candidates.append(topic.strip())
    if not candidates:
        return "skipped: no topic configured"

    # Every status counts for "when was it last queued"; only pending and
    # active tasks block a topic. Deduping against pending alone requeued
    # topic 1 as soon as the bridge claimed it.
    open_descs: set[str] = set()
    last_queued: dict[str, str] = {}
    # The newest research task of any topic: a failed one means the bridge
    # is broken (e.g. an expired claude login), which the status must say.
    newest: tuple[str, str] = ("", "")
    for task in brain_db.list_tasks():
        desc = task["description"]
        created = task["created_at"] or ""
        if task["status"] in ("pending", "active"):
            open_descs.add(desc)
        last_queued[desc] = max(last_queued.get(desc, ""), created)
        if desc.startswith("research:tome:") and created > newest[0]:
            newest = (created, task["status"])
    previous_failed = newest[1] == "failed"

    descs = [f"research:tome: {t}" for t in dict.fromkeys(candidates)]
    eligible = [d for d in descs if d not in open_descs]
    if not eligible:
        return "skipped: all candidate topics already queued"
    # Never-queued topics ("") first, then least recently queued; ties keep
    # the configured order (min is stable).
    desc = min(eligible, key=lambda d: last_queued.get(d, ""))
    brain_db.create_task(desc, priority=3, source="schedule")
    status = f"queued '{common._task_text(desc, 80)}'"
    if previous_failed:
        status = f"error: the last research task failed; {status}"
    return status
