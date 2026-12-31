"""File research findings as GitHub issues in the owner's repos (TR-035).

The one generator that publishes without approval, and only in repos the
profile's `repo_issues` block names. `issue_ideas` decides and writes the
text; `github_issues` talks to GitHub.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import github_issues
import issue_ideas
import llm
import research_router
import telegram
import tenant_profile
from errors import UpstreamError, describe
from generators import common

logger = logging.getLogger("clawrange.generators")

# Older research is not judged, so turning this on does not work through
# months of it.
WINDOW = timedelta(days=14)
# LLM calls per repo and run.
MAX_JUDGED = 3
_VERDICT_TOKENS = 1500


def _mark(slug: str, task_id: str) -> str:
    return f"repo_issue:{slug}:{task_id}"


def _new_research(brain_db, slug: str) -> list[dict]:
    """Scheduled research this repo has not been judged on, newest first.

    Only the schedule's own: a topic the owner asked about in chat may be
    private, and the issue may be public.
    """
    since = (datetime.now(UTC) - WINDOW).isoformat()
    tasks = [
        t
        for t in brain_db.list_tasks(status="completed")
        if t["source"] == "schedule"
        and research_router.TOME_TASK_RE.match(t["description"])
        and (t.get("completed_at") or "") >= since
        and t.get("result")
        and brain_db.get_mark(_mark(slug, t["id"])) is None
    ]
    return sorted(tasks, key=lambda t: t["completed_at"], reverse=True)


async def _judge(slug: str, repo: github_issues.Repo, evidence: str) -> dict:
    prompt = issue_ideas.judge_prompt(
        slug,
        f"{repo.owner}/{repo.name}",
        repo.description,
        repo.readme,
        [i.title for i in repo.issues],
        evidence,
    )
    reply = await llm._llm_call(prompt, max_tokens=_VERDICT_TOKENS)
    if not reply:
        raise UpstreamError(f"no LLM answer ({llm.describe_last_failure()})")
    try:
        return issue_ideas.parse_verdict(reply)
    except ValueError as exc:
        raise UpstreamError(str(exc)) from exc


class _Run:
    """What one run did, for the schedule's status."""

    def __init__(self) -> None:
        self.filed: list[str] = []
        self.errors: list[str] = []
        self.refused = 0
        self.capped: list[str] = []

    def status(self) -> str:
        parts = []
        if self.errors:
            parts.append("error: " + "; ".join(self.errors))
        if self.filed:
            noun = "issue" if len(self.filed) == 1 else "issues"
            parts.append(f"filed {len(self.filed)} {noun} ({', '.join(self.filed)})")
        elif self.refused:
            noun = "finding" if self.refused == 1 else "findings"
            parts.append(f"nothing filed: {self.refused} {noun} below the bar")
        if self.capped:
            parts.append(f"weekly limit reached for {', '.join(self.capped)}")
        return "; ".join(parts) or "skipped: no new research to judge"


async def _filed(brain_db, slug: str, task_id: str, issue, run: _Run) -> None:
    brain_db.set_mark(_mark(slug, task_id), f"filed #{issue.number}")
    run.filed.append(f"{slug} #{issue.number}")
    # A failed send stays in the alert log and is caught up later (TR-033).
    await telegram.notify(f"📌 New issue in {slug}: {issue.title}\n{issue.url}")


async def _file_for(
    brain_db, project: dict, cfg: issue_ideas.IssueConfig, run: _Run
) -> None:
    """At most one new issue for one repo. Raises UpstreamError with nothing
    marked for the finding at hand, so the next run tries it again."""
    slug = project["slug"]
    research = _new_research(brain_db, slug)
    if not research:
        return
    repo = await github_issues.open_repo(project["owner"], project["repo"], cfg.label)

    # An earlier create GitHub took but never confirmed.
    waiting = []
    for task in research:
        mark = issue_ideas.marker(task["id"])
        done = next((i for i in repo.issues if mark in i.body), None)
        if done:
            await _filed(brain_db, slug, task["id"], done, run)
        else:
            waiting.append(task)

    week_ago = datetime.now(UTC) - timedelta(days=7)
    recent = [
        i
        for i in repo.issues
        if issue_ideas.MARKER_PREFIX in i.body and i.created_at >= week_ago
    ]
    if len(recent) >= cfg.max_per_week:
        if waiting:
            run.capped.append(slug)
        return

    titles = [i.title for i in repo.issues]
    for task in waiting[:MAX_JUDGED]:
        verdict = await _judge(slug, repo, task["result"])
        why = issue_ideas.rejection(verdict, task["result"], titles, cfg)
        if why:
            logger.info("repo_issues: %s: task %s: %s", slug, task["id"], why)
            brain_db.set_mark(_mark(slug, task["id"]), f"no: {why}")
            run.refused += 1
            continue
        issue = await github_issues.create_issue(
            repo,
            issue_ideas.issue_title(verdict),
            issue_ideas.issue_body(verdict, task["result"], task["id"]),
            cfg.label,
        )
        await _filed(brain_db, slug, task["id"], issue, run)
        return


async def repo_issues_generator(
    brain_db, schedule_id: str | None = None, **kwargs
) -> None:
    """Judge new scheduled research against each repo in the profile's
    `repo_issues` block and file what clears the bar, one issue per repo and
    run. Records its outcome on ``schedule_id``'s row."""

    def record(status: str) -> None:
        common._record_status(brain_db, schedule_id, status)
        logger.info("repo_issues: %s", status)

    try:
        profile = tenant_profile.load_profile()
        cfg = issue_ideas.parse_config(
            profile.raw.get("repo_issues"), {p["slug"] for p in profile.projects}
        )
    except Exception as exc:
        record(f"error: profile unavailable: {describe(exc)[:160]}")
        return
    if cfg is None:
        record("skipped: the profile has no repo_issues block")
        return
    if not github_issues.is_configured():
        record("error: GITHUB_PAT is not set")
        return

    run = _Run()
    for project in common._tracked_projects(brain_db, list(cfg.projects)):
        try:
            await _file_for(brain_db, project, cfg, run)
        except UpstreamError as exc:
            # One repo's trouble must not cost the others their turn.
            run.errors.append(f"{project['slug']}: {common._redact_urls(str(exc))}")
    record(run.status())
