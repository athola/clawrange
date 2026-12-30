"""Generators that only queue scan tasks: morning scan, weekly traffic,
awesome lists and custom scans. They deliver nothing to Telegram.
"""

from __future__ import annotations

import logging

import github_search
import reddit_search
import tenant_profile
from brain_db import project_list
from generators import common

logger = logging.getLogger("clawrange.generators")


async def morning_scan_generator(
    brain_db, project_slugs: list[str] | None = None, **kwargs
) -> None:
    """Generate Reddit + GitHub scan tasks for each tracked project."""
    projects = common._tracked_projects(brain_db, project_slugs)

    for project in projects:
        topics = project_list(project, "topics")
        subreddits = project_list(project, "subreddits")
        search_terms = project_list(project, "search_terms")
        slug = project["slug"]

        topic_str = ", ".join(topics[:3]) if topics else slug
        sub_str = ", ".join(subreddits[:5]) if subreddits else "project defaults"

        if not reddit_search.retired():
            desc = (
                f"Scan reddit for {slug}: search '{topic_str}' across {sub_str}. "
                f"Surface posts where commenting would be relevant."
            )
            brain_db.create_task(desc, priority=3, source="schedule")
            logger.info("morning_scan: enqueued reddit task for %s", slug)

        term_str = ", ".join(search_terms[:3]) if search_terms else topic_str
        desc2 = (
            f"Scan github for {slug}: find adjacent repos and recent issues "
            f"asking about {term_str}."
        )
        brain_db.create_task(desc2, priority=3, source="schedule")
        logger.info("morning_scan: enqueued github task for %s", slug)


async def weekly_traffic_generator(
    brain_db, project_slugs: list[str] | None = None, **kwargs
) -> None:
    """Generate traffic snapshot tasks for each tracked project."""
    projects = common._tracked_projects(brain_db, project_slugs)

    for project in projects:
        owner = project["owner"]
        repo = project["repo"]
        slug = project["slug"]

        desc = (
            f"Weekly traffic snapshot for {owner}/{repo}: pull "
            f"views/clones/uniques and stargazer delta. Compare to previous week."
        )
        brain_db.create_task(desc, priority=4, source="schedule")
        logger.info("weekly_traffic: enqueued task for %s", slug)


def _awesome_lists(lists: list[str] | None) -> list[tuple[str, str]]:
    """ "owner/repo" lists to watch: the profile's `awesome_lists` (tenant
    data; none by default). A schedule's `lists` kwarg overrides it with
    owner/repo entries, or narrows it by bare repo name."""
    profile = tenant_profile.active_profile()
    configured = [
        str(x) for x in ((profile.raw.get("awesome_lists") or []) if profile else [])
    ]
    if lists:
        full = [x for x in lists if "/" in x]
        names = {x for x in lists if "/" not in x}
        lists = full + [x for x in configured if x.partition("/")[2] in names]
    else:
        lists = configured
    out = []
    for entry in lists:
        owner, _, repo = str(entry).partition("/")
        if owner and repo:
            out.append((owner, repo))
        else:
            logger.warning("awesome_lists_watch: %r is not owner/repo", entry)
    return out


async def awesome_lists_watch_generator(
    brain_db, lists: list[str] | None = None, schedule_id: str | None = None, **kwargs
) -> None:
    """Check awesome-lists for tracked projects, enqueue PR tasks when missing.

    ``schedule_id``'s status names the lists that could not be read.
    """

    def record(status: str) -> None:
        common._record_status(brain_db, schedule_id, status)
        logger.info("awesome_lists_watch: %s", status)

    projects = brain_db.list_projects()
    target_lists = _awesome_lists(lists)
    if not target_lists:
        record("skipped: no lists configured")
        return

    unreadable: list[str] = []
    queued = 0
    for list_owner, list_repo in target_lists:
        target_urls = [f"github.com/{p['owner']}/{p['repo']}" for p in projects]
        found = await github_search.check_awesome_list(
            list_owner, list_repo, target_urls
        )
        if found is None:
            logger.warning(
                "awesome_lists_watch: %s/%s unreadable, skipping (no tasks queued)",
                list_owner,
                list_repo,
            )
            unreadable.append(f"{list_owner}/{list_repo}")
            continue
        pending = {t["description"] for t in brain_db.list_tasks(status="pending")}

        for project in projects:
            url = f"github.com/{project['owner']}/{project['repo']}"
            if not found.get(url, False):
                posture = project.get("posture", "")
                # A drafting job: no scanner takes it, so it goes to the LLM.
                desc = (
                    f"Awesome-list watch: {project['slug']} not yet listed in "
                    f"{list_owner}/{list_repo}. Draft a PR description and "
                    f"submission plan. Posture: {posture}"
                )
                if desc in pending:
                    continue
                brain_db.create_task(desc, priority=3, source="schedule")
                queued += 1
                logger.info(
                    "awesome_lists_watch: %s missing from %s/%s",
                    project["slug"],
                    list_owner,
                    list_repo,
                )

    names = ", ".join(unreadable)
    if len(unreadable) == len(target_lists):
        record(f"error: no list could be read ({names})")
        return
    total = len(target_lists)
    status = f"ok ({total - len(unreadable)}/{total} lists read, {queued} tasks queued)"
    record(f"{status}; unreadable: {names}" if unreadable else status)


async def custom_scan_generator(
    brain_db,
    topic: str = "",
    project_slug: str | None = None,
    **kwargs,
) -> None:
    """Generic scan generator for user-created schedules."""
    slug_ctx = f" for {project_slug}" if project_slug else ""
    desc = f"Custom scan{slug_ctx}: {topic}"
    brain_db.create_task(desc, priority=3, source="schedule")
    logger.info("custom_scan: enqueued '%s'", desc[:80])
