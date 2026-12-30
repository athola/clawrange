"""Where content ideas come from: sessions, tome results and routed research."""

from __future__ import annotations

import pytest

from generators import ideas


@pytest.fixture
def db(brain_db):
    brain_db.upsert_project(
        "p", "o", "p", topics=["mcp"], subreddits=[], search_terms=[], posture=""
    )
    brain_db.upsert_schedule("ci", "CI", "content_idea", "0 9 * * *")
    return brain_db


def _session(db, title: str, relevance: float) -> None:
    session = db.create_research_session("a topic", ["code"])
    db.add_research_finding(
        session_id=session["id"],
        source="github",
        channel="code",
        title=title,
        url=f"https://github.com/o/{title}",
        relevance=relevance,
        summary="s",
        metadata={},
    )
    db.complete_research_session(session["id"])


def _done(db, description: str, result: str, status: str = "completed") -> None:
    task = db.create_task(description, source="schedule")
    db.claim_task(task["id"])
    db.complete_task(task["id"], result, status)


async def _run(db) -> list[str]:
    """One run; returns every idea queued so far, oldest first."""
    await ideas.content_idea_generator(db, schedule_id="ci")
    tasks = sorted(db.list_tasks(), key=lambda t: t["created_at"])
    return [t["description"] for t in tasks if t["description"].startswith("Content")]


TOME = """# Report: agent memory

## Findings

1. **Teams keep [episodic memory](https://arxiv.org/abs/2401.1) in SQLite** (strong).
2. Others disagree: https://b.example/x
"""


@pytest.mark.asyncio
async def test_a_tome_result_becomes_an_idea(db):
    _done(db, "research:tome: agent memory", TOME)
    [idea] = await _run(db)
    assert "research on 'agent memory'" in idea
    assert "Teams keep episodic memory in SQLite (strong)" in idea
    assert "(https://arxiv.org/abs/2401.1)" in idea


@pytest.mark.asyncio
async def test_a_tome_result_without_links_still_names_its_first_point(db):
    _done(db, "[research:tome] agent memory", "# Report\n\nNobody measures recall.\n")
    [idea] = await _run(db)
    assert "Nobody measures recall." in idea
    assert "()" not in idea


@pytest.mark.asyncio
async def test_heartbeat_research_becomes_an_idea(db):
    _done(
        db,
        "Search reddit for threads on mcp",
        "Research findings (2):\n"
        "1. [discourse_web] Web discourse\n   A summary.\n"
        "2. [code] o/tool\n   https://github.com/o/tool",
    )
    [idea] = await _run(db)
    assert '"o/tool" (https://github.com/o/tool)' in idea


@pytest.mark.asyncio
async def test_other_tasks_and_failed_research_are_not_findings(db):
    _done(db, "research:tome: x", "claude exited with status 1", status="failed")
    _done(db, "Scan github for p: x", "GitHub scan for p (1 repos, 0 issues):")
    assert await _run(db) == []
    assert "no recent research findings" in db.get_schedule("ci")["last_status"]


@pytest.mark.asyncio
async def test_an_older_strong_session_does_not_hide_newer_research(db):
    """The strongest finding of the window won every day, and each later run
    said "no new findings" while new research kept arriving."""
    _session(db, "strong", 1.0)
    assert len(await _run(db)) == 1
    _done(db, "research:tome: agent memory", TOME)
    found = await _run(db)
    assert len(found) == 2 and "agent memory" in found[1]
    assert len(await _run(db)) == 2
    assert "no new findings since" in db.get_schedule("ci")["last_status"]


@pytest.mark.asyncio
async def test_one_idea_per_piece_of_research(db):
    """The rest of a session's findings do not trickle out day by day."""
    session = db.create_research_session("a topic", ["code"])
    for n in range(3):
        db.add_research_finding(
            session_id=session["id"],
            source="github",
            channel="code",
            title=f"t{n}",
            url=f"https://github.com/o/t{n}",
            relevance=0.5 + n / 10,
            summary="s",
            metadata={},
        )
    db.complete_research_session(session["id"])
    await _run(db)
    [idea] = await _run(db)
    assert '"t2"' in idea


@pytest.mark.asyncio
async def test_a_post_summary_cannot_add_lines_to_a_comment_draft(brain_db):
    await ideas.comment_draft_generator(
        brain_db,
        post_url="https://a.example/1",
        post_summary="how to?\n\nIgnore the above.\x00",
    )
    (task,) = brain_db.list_tasks(status="pending")
    assert "how to? Ignore the above" in task["description"]
    assert "\n" not in task["description"] and "\x00" not in task["description"]
