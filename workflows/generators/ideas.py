"""Content ideas from finished research, and comment drafts.

Both queue tasks for a human to approve; nothing here posts anything.
"""

from __future__ import annotations

import logging
import re

import heartbeat
import research_router
import tenant_profile
from brain_db import project_list
from generators import common

logger = logging.getLogger("clawrange.generators")


# Findings without a score of their own, on the research scale: a deep dig
# outranks most single hits, a routed heartbeat task about equals one.
_TOME_RELEVANCE = 0.8
_ROUTED_RELEVANCE = 0.5
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _prose(line: str) -> str:
    """A Markdown line's words: no links, marks or leading bullet."""
    text = re.sub(r"https?://\S+", "", _MD_LINK.sub(r"\1", line))
    text = re.sub(r"[*_`#>|]", "", text)
    return re.sub(r"^\W*(?:\d+[.)\]]\s+)?", "", text).strip(" -:()[]")


def _task_finding(task: dict) -> dict | None:
    """What a completed research task found, as a finding, or None.

    The tome bridge and the heartbeat's research route leave their answer on
    the task, not in a research session.
    """
    desc, result = task["description"], task.get("result") or ""
    if tome := heartbeat._TOME_TASK_RE.match(desc):
        topic = desc[tome.end() :].strip()
        lines = [ln for ln in result.splitlines() if len(_prose(ln).split()) > 2]
        if not lines:
            return None
        cited = [ln for ln in lines if research_router.links_in(ln)]
        line = (cited or lines)[0]
        links = research_router.links_in(line) or research_router.links_in(result)
        return {
            "topic": topic,
            "title": _prose(line),
            "url": links[0] if links else "",
            "relevance": _TOME_RELEVANCE,
        }
    if result.startswith(research_router.RESEARCH_RESULT_PREFIX):
        found = research_router.top_finding(result)
        if found:
            title, url = found
            return {
                "topic": desc,
                "title": title,
                "url": url,
                "relevance": _ROUTED_RELEVANCE,
            }
    return None


def _best_findings(brain_db, window: int) -> tuple[list[dict], str]:
    """The best finding of each of the `window` newest pieces of research
    (sessions and research tasks), strongest first and newest first on a
    tie, and when the newest of them finished."""
    found: list[tuple[str, dict]] = []
    for s in brain_db.list_research_sessions(limit=window):
        findings = (brain_db.get_research_session(s["id"]) or {}).get("findings")
        if findings:
            best = max(findings, key=lambda f: f.get("relevance") or 0)
            found.append((s.get("created_at") or "", {**best, "topic": s["topic"]}))
    for task in brain_db.list_tasks(status="completed"):
        if finding := _task_finding(task):
            found.append((task.get("completed_at") or "", finding))
    found.sort(key=lambda item: item[0], reverse=True)
    found = found[:window]
    newest = found[0][0] if found else ""
    found.sort(key=lambda item: item[1].get("relevance") or 0, reverse=True)
    return [f for _, f in found], newest


async def content_idea_generator(
    brain_db,
    project_slugs: list[str] | None = None,
    sessions_window: int = 5,
    schedule_id: str | None = None,
    **kwargs,
) -> None:
    """Turn recent research findings into content ideas per project.

    Reads the `sessions_window` most recent pieces of research from the
    brain (research sessions, finished tome tasks and research the heartbeat
    ran) and, for each tracked project, enqueues a single content-idea task:
    the strongest finding that has not been an idea yet, at most one per
    piece of research. Without that rule one strong old session would hide
    everything found after it.

    The generated task is intended to be picked up by the assistant (or
    the operator) and elaborated into one of:
    - a technical blog post (lead),
    - a Reddit comment (engage),
    - or an X thread (broadcast).

    The generator never auto-posts. It only proposes; the operator approves.
    Records its outcome on ``schedule_id``'s row when one is given.
    """

    def record(status: str) -> None:
        common._record_status(brain_db, schedule_id, status)
        logger.info("content_idea: %s", status)

    projects = common._tracked_projects(brain_db, project_slugs)
    if not projects:
        record("skipped: no tracked projects")
        return

    findings, newest = _best_findings(brain_db, sessions_window)
    if not findings:
        record("skipped: no recent research findings")
        return

    # Every status: a handled idea for the same finding must not come back
    # tomorrow just because it is no longer pending.
    existing = {t["description"] for t in brain_db.list_tasks()}

    queued = 0
    for project in projects:
        slug = project["slug"]
        posture = project.get("posture", "")
        topics = project_list(project, "topics")
        topic_hint = ", ".join(topics[:3]) if topics else slug

        for finding in findings:
            # Some channels (e.g. TRIZ analogies) carry no URL; cite without
            # the parens rather than rendering a dangling "()" in the task.
            url = finding.get("url")
            citation = f" ({common._task_text(url, 300)})" if url else ""
            desc = (
                f"Content idea for {slug}: research on "
                f"'{common._task_text(finding['topic'])}' "
                f'surfaced "{common._task_text(finding["title"])}"{citation}. '
                f"Draft three angles - "
                f"(1) technical post tying this to {topic_hint}, "
                f"(2) useful Reddit/HN comment offering specifics, "
                f"(3) short X thread on the lesson. "
                f"Posture: {posture}"
            )
            if desc not in existing:
                brain_db.create_task(desc, priority=3, source="schedule")
                queued += 1
                logger.info("content_idea: enqueued idea for %s", slug)
                break
        else:
            logger.info("content_idea: %s has every idea already", slug)
    if queued:
        record(f"queued {queued} ideas")
    else:
        # Every finding was an idea already until new research lands, so
        # this is what a stalled research feed looks like from here.
        record(f"skipped: no new findings since {newest[:10] or '?'}")


async def comment_draft_generator(
    brain_db,
    post_url: str = "",
    post_summary: str = "",
    project_slug: str | None = None,
    **kwargs,
) -> None:
    """Draft a useful, non-promotional comment for a target post.

    The output is a *draft*, never an auto-post. We follow the
    community-first marketing playbook: lead with specific,
    helpful content; mention a product only when it directly
    answers the question the post asks.

    Inputs:
    - post_url: Reddit/HN/blog URL the draft is responding to.
    - post_summary: optional one-line summary of what OP asked.
    - project_slug: optional project whose posture should color
      the draft (e.g. mention a plugin-marketplace project when the
      post is about plugin discovery).

    Emits a single task tagged 'comment_draft' for human review.
    """
    if not post_url or not post_url.strip():
        logger.info("comment_draft: missing post_url, skipping")
        return

    posture = ""
    project_name = project_slug or "(no project context)"
    if project_slug:
        proj = brain_db.get_project(project_slug)
        if proj:
            posture = proj.get("posture", "")
        else:
            logger.info(
                "comment_draft: unknown project slug %s, using defaults",
                project_slug,
            )

    # Someone else's post, in a task an agent later reads as instructions.
    post_url = common._task_text(post_url, 500)
    summary = common._task_text(post_summary, 300)
    summary_clause = f" OP context: {summary}." if summary else ""
    posture_clause = f" Posture: {posture}" if posture else ""

    desc = (
        f"[DRAFT] Comment draft for {project_name} on {post_url}.{summary_clause} "
        f"Write a useful 3-5 sentence reply that leads with concrete advice and "
        f"only mentions the product if directly relevant. Honest, specific, no "
        f"hype. Never auto-post - this draft is for "
        f"{tenant_profile.operator_name()} to review and send "
        f"manually.{posture_clause}"
    )
    brain_db.create_task(desc, priority=2, source="schedule")
    logger.info("comment_draft: enqueued draft task for %s", post_url)
