"""Tests for the research_pulse generator.

Research only runs via ``POST /research`` or the tome bridge; the LLM
personas have no tool that can issue a POST, so a research task queued
for the agent hits a dead end. ``research_pulse_generator`` closes that
gap server-side: when research has gone stale it enqueues a
``research:tome: <topic>`` task that ``scripts/tome_bridge.py`` already
recognises and runs through the local ``/tome:research`` session.
"""

from datetime import UTC, datetime, timedelta

import pytest

from generators import GENERATORS, research_jobs
from tests.helpers import pending_descs

TOME_PREFIX = "research:tome:"


def _backdate_latest_session(hours: int, *, brain_db) -> None:
    """Push the most recent research session's created_at into the past."""
    old = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    sid = brain_db.list_research_sessions(limit=1)[0]["id"]
    brain_db._conn.execute(
        "UPDATE research_sessions SET created_at = ? WHERE id = ?", (old, sid)
    )
    brain_db._conn.commit()


def test_registered_in_generators():
    assert "research_pulse" in GENERATORS


@pytest.mark.asyncio
async def test_enqueues_tome_task_when_no_research(brain_db):
    await research_jobs.research_pulse_generator(
        brain_db, topics=["trade-skill knowledge capture tooling 2025"]
    )
    pending = pending_descs(brain_db=brain_db)
    assert pending == ["research:tome: trade-skill knowledge capture tooling 2025"]


@pytest.mark.asyncio
async def test_skips_when_research_is_fresh(brain_db):
    # A session created just now is well inside the 24h window.
    brain_db.create_research_session("anything recent", ["discourse"])
    await research_jobs.research_pulse_generator(brain_db, topics=["skrills gaps"])
    assert pending_descs(brain_db=brain_db) == []


@pytest.mark.asyncio
async def test_enqueues_when_research_is_stale(brain_db):
    brain_db.create_research_session("old topic", ["discourse"])
    _backdate_latest_session(hours=48, brain_db=brain_db)
    await research_jobs.research_pulse_generator(brain_db, topics=["skrills gaps"])
    assert pending_descs(brain_db=brain_db) == ["research:tome: skrills gaps"]


@pytest.mark.asyncio
async def test_dedups_already_pending_tome_task(brain_db):
    brain_db.create_task("research:tome: skrills gaps", source="schedule")
    await research_jobs.research_pulse_generator(brain_db, topics=["skrills gaps"])
    # Still exactly one — no duplicate enqueued.
    assert pending_descs(brain_db=brain_db) == ["research:tome: skrills gaps"]


@pytest.mark.asyncio
async def test_rotates_to_next_unqueued_topic(brain_db):
    brain_db.create_task("research:tome: topic A", source="schedule")
    await research_jobs.research_pulse_generator(
        brain_db, topics=["topic A", "topic B"]
    )
    assert "research:tome: topic B" in pending_descs(brain_db=brain_db)


@pytest.mark.asyncio
async def test_falls_back_to_tracked_project_topics(brain_db):
    brain_db.upsert_project(
        "skrills", "athola", "skrills", topics=["chrome extension knowledge capture"]
    )
    await research_jobs.research_pulse_generator(brain_db)
    assert pending_descs(brain_db=brain_db) == [
        "research:tome: chrome extension knowledge capture"
    ]


@pytest.mark.asyncio
async def test_skips_when_no_topic_available(brain_db):
    # No explicit topics and no tracked projects -> nothing to research.
    await research_jobs.research_pulse_generator(brain_db)
    assert pending_descs(brain_db=brain_db) == []


# ─── Schedule status (APScheduler fires bypass run_schedule_now) ─────


def _status(brain_db, sid="pulse"):
    return brain_db.get_schedule(sid)["last_status"]


@pytest.mark.asyncio
async def test_records_queued_status(brain_db):
    brain_db.upsert_schedule("pulse", "P", "research_pulse", "0 6 * * *")
    await research_jobs.research_pulse_generator(
        brain_db, topics=["skrills gaps"], schedule_id="pulse"
    )
    assert _status(brain_db) == "queued 'research:tome: skrills gaps'"


@pytest.mark.asyncio
async def test_records_skip_when_fresh(brain_db):
    brain_db.upsert_schedule("pulse", "P", "research_pulse", "0 6 * * *")
    brain_db.create_research_session("anything recent", ["discourse"])
    await research_jobs.research_pulse_generator(
        brain_db, topics=["skrills gaps"], schedule_id="pulse"
    )
    assert _status(brain_db) == "skipped: research is fresh"


@pytest.mark.asyncio
async def test_previous_failed_task_reads_as_error(brain_db):
    brain_db.upsert_schedule("pulse", "P", "research_pulse", "0 6 * * *")
    t = brain_db.create_task("research:tome: older topic", source="schedule")
    tid = t["id"] if isinstance(t, dict) else t
    brain_db._conn.execute("UPDATE tasks SET status='failed' WHERE id=?", (tid,))
    brain_db._conn.commit()
    await research_jobs.research_pulse_generator(
        brain_db, topics=["skrills gaps"], schedule_id="pulse"
    )
    status = _status(brain_db)
    assert status.startswith("error: the last research task failed")
    assert "skrills gaps" in status


@pytest.mark.asyncio
async def test_no_schedule_id_records_nothing(brain_db):
    brain_db.upsert_schedule("pulse", "P", "research_pulse", "0 6 * * *")
    await research_jobs.research_pulse_generator(brain_db, topics=["skrills gaps"])
    assert _status(brain_db) is None
