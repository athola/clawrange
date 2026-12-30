"""The hot pulse: fresh Reddit posts, from Reddit or from web search.

Owns the throttle and quiet-hours state. Read and set both as attributes of
this module (``pulse._LAST_HOT_PULSE_DELIVERY_AT``): they are rebound, so an
imported name goes stale. Do not import ``morning`` here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import llm
import reddit_search
import reddit_web
import rundown
import telegram
import tenant_profile
from brain_db import project_list
from errors import UpstreamError
from generators import common, post_picks

if TYPE_CHECKING:
    from reddit_search import RedditPost

logger = logging.getLogger("clawrange.generators")

# In-memory throttle state for the hot_pulse generator. However often the
# schedule fires, Telegram delivery is gated to once per
# `min_delivery_interval_minutes` (default 15min) to keep the operator's
# chat from getting spammed. Resets on workflows restart —
# acceptable for a single-uvicorn-worker service where restarts are
# rare and a one-off extra delivery after restart is harmless.
_LAST_HOT_PULSE_DELIVERY_AT: datetime | None = None

# Tracks whether the most recent hot_pulse fire was suppressed by the
# quiet-hours gate. Used so we write the schedule status row exactly
# once per night (on the boundary fire entering quiet hours) instead
# of on every fire — keeps the schedule history readable when the operator
# wakes up. Flag flips back to False on the first non-quiet fire,
# which then naturally writes "ok (N picks)" / "throttled" status as
# part of the normal flow.
_HOT_PULSE_IN_QUIET_HOURS: bool = False


# Quiet-hours check (patchable by name in tests): the shared hour window.
_is_quiet_hours = tenant_profile.hour_in_window


def _render_pick_lines(
    post: RedditPost,
    topics: list[str],
    terms: list[str],
    is_bonus: bool,
) -> list[str]:
    """Render one pick as a 3-line block: title-with-link / facts / why.

    The link is the literal post.url so it works as a tap target in
    Telegram clients regardless of Markdown rendering quirks."""
    # Reddit titles are untrusted: strip Markdown control characters so a
    # title can't break or inject into the `[title](url)` link.
    title = rundown._clean_title(post.title) or "(untitled)"
    star = "★ " if is_bonus else ""
    return [
        f"  • {star}[{title}]({post.url})",
        f"    {post_picks._pick_facts(post, topics, terms, is_bonus)}",
        f"    Why: {post_picks._comment_angle(post)}",
    ]


def _pulse_gated(
    brain_db,
    now: datetime,
    schedule_id: str,
    min_delivery_interval_minutes: int,
    quiet_hours_start: int,
    quiet_hours_end: int,
    quiet_hours_tz: str | None,
) -> bool:
    """True when this fire must not scan or send: quiet hours, or too soon
    after the last delivery. Records why on the schedule row.

    Telegram delivery is throttled to once per
    `min_delivery_interval_minutes` (default 15min). A throttled fire
    skips the search and Telegram and only updates the schedule's
    last_run/last_status, so the operator can see the schedule is alive.
    """
    global _HOT_PULSE_IN_QUIET_HOURS

    # Quiet-hours gate: skip Reddit + Telegram entirely when the
    # operator is asleep: default 00:00-05:00 in the operator timezone
    # (assistant.timezone / SCHEDULER_TZ) unless the schedule passes
    # quiet_hours_tz. Status row is written
    # exactly once on the boundary fire entering quiet hours; later
    # fires inside the window are silent to avoid 60 status writes
    # per night. On the first non-quiet fire after the window the
    # flag clears and the normal flow resumes (and naturally rewrites
    # last_status with "ok"/"throttled" as part of delivery).
    quiet_hours_tz = quiet_hours_tz or tenant_profile.operator_timezone()
    in_quiet = _is_quiet_hours(now, quiet_hours_start, quiet_hours_end, quiet_hours_tz)
    if in_quiet:
        if not _HOT_PULSE_IN_QUIET_HOURS:
            local_now = now.astimezone(ZoneInfo(quiet_hours_tz)).strftime("%H:%M")
            common._record_status(
                brain_db,
                schedule_id,
                f"quiet hours (entered at {local_now} {quiet_hours_tz}, "
                f"resume {quiet_hours_end:02d}:00)",
                when=now,
            )
            _HOT_PULSE_IN_QUIET_HOURS = True
            logger.info(
                "hot_pulse: entering quiet hours (%02d:00-%02d:00 %s), "
                "suppressing delivery until window ends",
                quiet_hours_start,
                quiet_hours_end,
                quiet_hours_tz,
            )
        return True
    if _HOT_PULSE_IN_QUIET_HOURS:
        logger.info("hot_pulse: exiting quiet hours, resuming normal delivery")
        _HOT_PULSE_IN_QUIET_HOURS = False

    # Delivery throttle: Telegram delivery is gated to once per
    # min_delivery_interval_minutes. On throttled fires we skip the scan
    # and Telegram and just update the schedule status, so the operator
    # sees the schedule is still alive.
    if _LAST_HOT_PULSE_DELIVERY_AT is not None:
        elapsed_min = (now - _LAST_HOT_PULSE_DELIVERY_AT).total_seconds() / 60.0
        if elapsed_min < min_delivery_interval_minutes:
            common._record_status(
                brain_db,
                schedule_id,
                f"throttled ({elapsed_min:.1f}m of {min_delivery_interval_minutes}m)",
                when=now,
            )
            logger.info(
                "hot_pulse: throttled — %.1fm since last delivery (min interval %dm)",
                elapsed_min,
                min_delivery_interval_minutes,
            )
            return True
    return False


async def hot_pulse_generator(
    brain_db,
    project_slugs: list[str] | None = None,
    extra_subreddits: list[str] | None = None,
    max_per_project: int = 25,
    window: str = "15m",
    min_relevance: float = 1.0,
    min_delivery_interval_minutes: int = 15,
    quiet_hours_start: int = 0,
    quiet_hours_end: int = 5,
    quiet_hours_tz: str | None = None,
    schedule_id: str = "hot_pulse",
    web_max_age_days: int = 10,
    web_max_results: int = 10,
    web_min_interval_minutes: int = 60,
    **kwargs,
) -> None:
    """Reddit pulse for brand-new comment candidates.

    Gates the fire (`_pulse_gated`), searches (`_scan_for_pulse`), then
    records the cycle and delivers its picks (`_report_pulse`).

    Skips Telegram delivery silently when no fresh picks exist
    (logged as a heartbeat WARNING so the cron is still observable).
    """
    now = datetime.now(UTC)

    if _pulse_gated(
        brain_db,
        now,
        schedule_id,
        min_delivery_interval_minutes=min_delivery_interval_minutes,
        quiet_hours_start=quiet_hours_start,
        quiet_hours_end=quiet_hours_end,
        quiet_hours_tz=quiet_hours_tz,
    ):
        return

    plan = post_picks._scan_plan(brain_db, project_slugs, extra_subreddits, "hot_pulse")
    if plan is None:
        return
    projects, scan_subreddits, project_sub_sets = plan

    if not reddit_search.retired():
        try:
            reddit_search._parse_since_hours(window)
        except ValueError as exc:
            # Every search would fail on it, which reads as a quiet cycle.
            common._record_status(brain_db, schedule_id, f"error: window: {exc}")
            logger.warning("hot_pulse: window: %s", exc)
            return

    scan = await _scan_for_pulse(
        brain_db,
        projects,
        scan_subreddits,
        window,
        min_relevance,
        web_max_age_days,
        web_max_results,
        web_min_interval_minutes,
    )
    if scan.searched and not scan.held and not scan.outage:
        post_picks._record_impressions(brain_db, scan_subreddits, project_sub_sets)
    await _report_pulse(
        brain_db, schedule_id, projects, scan_subreddits, scan, max_per_project, now
    )


async def _report_pulse(
    brain_db,
    schedule_id: str,
    projects: list[dict],
    scan_subreddits: list[str],
    scan: _PulseScan,
    max_per_project: int,
    now: datetime,
) -> None:
    """Record the cycle on the schedule row and send its picks, if any.

    Only a full delivery marks the picks seen and starts the throttle, which
    counts from `now`, the start of the fire.
    """
    global _LAST_HOT_PULSE_DELIVERY_AT

    by_project, by_project_by_category = _cap_pulse_picks(
        scan.candidates, max_per_project
    )
    n_picks = sum(len(v) for v in by_project.values())

    # Update the schedule's last_run/last_status so the operator can
    # see the cron is firing even on silent cycles. APScheduler-driven
    # fires bypass run_schedule_now (which is what normally writes
    # those fields), so without this the schedule looks stale and the
    # operator can't distinguish "scheduler dead" from "no fresh hits".
    common._record_status(brain_db, schedule_id, scan.status(n_picks))

    if not any(by_project.values()):
        # Quiet pulse — no Telegram noise. Logged at WARNING level
        # (rather than INFO) so it's visible without changing the
        # default root logger config; this is the operator's only
        # visible signal that the schedule actually fired on cycles that
        # produced no picks.
        logger.warning(
            "hot_pulse: heartbeat — no fresh comment-worthy posts in "
            "last %s (scanned %d subs across %d projects)",
            scan.window_label,
            len(scan_subreddits),
            len(projects),
        )
        return

    pulse = _render_pulse(projects, by_project_by_category, scan.window_label)
    # Split at the 4096-char limit: an oversized message is rejected
    # whole by Telegram and every pick in it would be lost.
    sent, total = await telegram.notify_long(pulse)
    if sent < total:
        logger.warning(
            "hot_pulse: telegram delivered %d/%d msgs; not marking seen", sent, total
        )
        common._record_status(
            brain_db,
            schedule_id,
            common._delivery_status(sent, total, f"{n_picks} picks"),
        )
        return

    _mark_pulse_delivered(brain_db, [p["slug"] for p in projects], by_project)
    _LAST_HOT_PULSE_DELIVERY_AT = now
    logger.info(
        "hot_pulse: delivered %d fresh posts across %d projects",
        sum(len(v) for v in by_project.values()),
        sum(1 for v in by_project.values() if v),
    )


def _mark_pulse_delivered(
    brain_db, slugs: list[str], by_project: dict[str, list[tuple[RedditPost, float]]]
) -> None:
    """After a full delivery: never resurface these posts, and count their
    subreddits' hits.

    A delivered post is marked seen for ALL tracked projects (`slugs`), not
    just the one that owned it this fire. Plugs the cross-fire dedup leak
    where the same post otherwise pingpongs between projects on consecutive
    fires (loser project's is_seen(post, slug) check returns False because
    only the owner was marked).

    Dedup is via scan_cache `kind="reddit_pulse"` — a separate
    namespace from the morning_digest's `kind="reddit_post"`. That
    means a post seen by the pulse will still be eligible for the
    next morning_digest. Within the pulse's own stream, dedup also
    means a post caught at fire N (still 5min old) won't re-report
    at fires N+1 (10min old) and N+2 (15min old) — each post lands
    in Telegram exactly once.
    """
    for slug, picks in by_project.items():
        for post, _rel in picks:
            for s in slugs:
                brain_db.mark_seen("reddit_pulse", post.id, s)
            brain_db.record_subreddit_hit(post.subreddit, slug)


@dataclass
class _PulseScan:
    """One fire's candidates, where they came from and how the search went."""

    candidates: dict[str, tuple[dict, RedditPost, float, str]]
    source: str
    note: str
    window_label: str
    outage: bool = False
    held: bool = False
    searched: bool = True

    def status(self, n_picks: int) -> str:
        """The schedule row's text for this fire."""
        if self.held:
            return f"{self.source} held, 0 picks ({self.note})"
        if self.outage:
            return f"{self.source} outage, 0 picks ({self.note})"
        return f"ok ({n_picks} picks; {self.note})"


async def _scan_for_pulse(
    brain_db,
    projects: list[dict],
    scan_subreddits: list[str],
    window: str,
    min_relevance: float,
    web_max_age_days: int,
    web_max_results: int,
    web_min_interval_minutes: int,
) -> _PulseScan:
    """Search Reddit, or the web while Reddit is retired.

    While Reddit is retired (TR-028) the pulse reads Reddit through web
    search instead (TR-029, `_collect_web_pulse_candidates`): one paid
    search per project, at most once per `web_min_interval_minutes`
    however often it is fired, threads kept when their post id is within
    `web_max_age_days` (at most 10) of today's estimated newest id, and
    `window` unused. The gates, relevance floor, dedup and delivery
    are the same.
    """
    if reddit_search.retired() and not reddit_web.configured():
        return _PulseScan(
            {},
            "reddit",
            "reddit retired; web search not configured",
            window,
            searched=False,
        )
    if reddit_search.retired():
        web = await _collect_web_pulse_candidates(
            brain_db,
            projects,
            scan_subreddits,
            min_relevance,
            web_max_age_days,
            web_max_results,
            web_min_interval_minutes,
        )
        days = min(web_max_age_days, reddit_web.MAX_AGE_DAYS_CAP)
        return _PulseScan(
            web.candidates,
            "web search",
            web.note,
            f"{days}d, via web search",
            outage=web.failed_all,
            held=web.held,
        )
    # One health spans the fire so an outage is visible in the status
    # row instead of reading as a quiet "0 picks" cycle.
    health = reddit_search.SearchHealth()
    candidates = await _collect_pulse_candidates(
        brain_db, projects, scan_subreddits, health, window, min_relevance
    )
    return _PulseScan(
        candidates,
        "reddit",
        health.summary() if health.requests else "no reddit requests",
        window,
        outage=health.requests > 0 and health.ok == 0,
    )


def _keep_best_match(
    best_for_post: dict[str, tuple[dict, RedditPost, float, str]],
    project: dict,
    post: RedditPost,
    rel: float,
    query: str,
) -> None:
    """Give a pulse post to the project it matches best; the first wins ties."""
    prior = best_for_post.get(post.id)
    if prior is None or rel > prior[2]:
        best_for_post[post.id] = (project, post, rel, query)


async def _collect_pulse_candidates(
    brain_db,
    projects: list[dict],
    scan_subreddits: list[str],
    health: reddit_search.SearchHealth,
    window: str,
    min_relevance: float,
) -> dict[str, tuple[dict, RedditPost, float, str]]:
    """Unseen posts in the window that clear `min_relevance`, each routed
    to its best-matching project.

    Each entry tracks the project that claimed the post, the post object,
    the literal-match relevance (>= 1.0 for keyword hits, 0.5 for
    Reddit-search-only baseline), and the search query that brought the
    post back. The query becomes the "category bucket" the render groups by.

    Per project, searches the union of that project's subreddits +
    the AI-coding extras for posts created in the last `window`
    (default 15m). High-precision filter: a post must literally match
    a project topic (rel 1.0) or search_term (rel 1.5) in title or
    snippet — `min_relevance` (default 1.0) is the floor. The 15min
    upvote sample is too small to fall back on popularity, so the
    operator's stated rule applies: surface only the highly relevant,
    let the 24h morning_digest's popular-bonus tier handle the
    less-relevant-but-popular case.
    """
    best_for_post: dict[str, tuple[dict, RedditPost, float, str]] = {}
    for project in projects:
        slug = project["slug"]
        topics = project_list(project, "topics")
        terms = project_list(project, "search_terms")
        queries = (terms or topics or [slug])[:3]

        for query in queries:
            try:
                posts = await reddit_search.search_subreddits(
                    query,
                    scan_subreddits,
                    since=window,
                    sort="new",
                    limit_per_sub=10,
                    health=health,
                    feed_fallback=True,
                )
            except Exception as exc:
                logger.warning(
                    "hot_pulse: search failed for %s/%s: %s", slug, query, exc
                )
                continue

            for post in posts:
                if brain_db.is_seen("reddit_pulse", post.id, slug):
                    continue
                rel = post_picks._score_relevance(post, topics, terms)
                if rel < min_relevance:
                    continue
                _keep_best_match(best_for_post, project, post, rel, query)
    return best_for_post


@dataclass
class _WebPulse:
    """What the web-search pulse found: routed candidates and a status note."""

    candidates: dict[str, tuple[dict, RedditPost, float, str]]
    note: str
    failed_all: bool
    held: bool = False


async def _web_search_hold(
    brain_db, now: datetime, min_interval_minutes: int
) -> str | None:
    """Why the paid web search must not run now, or None when it may."""
    last = brain_db.get_mark(reddit_web.LAST_SEARCH_MARK)
    if last and min_interval_minutes > 0:
        try:
            since = (now - datetime.fromisoformat(last)).total_seconds() / 60
        except (ValueError, TypeError):
            since = None
        if since is not None and 0 <= since < min_interval_minutes:
            return (
                f"last web search {since:.0f}m ago, "
                f"min interval {min_interval_minutes}m"
            )
    if not await llm.search_allowed():
        return f"held by the balance floor (balance {llm.describe_balance()})"
    return None


async def _search_web_per_project(
    projects: list[dict], scan_subreddits: list[str], max_results: int
) -> tuple[list[tuple[dict, str, RedditPost]], int, list[str]]:
    """One web search per project over its first three search terms (or
    topics), limited to the scanned subreddits. Returns the (project, query,
    post) hits, the number of pages cited and one reason per failed search."""
    found: list[tuple[dict, str, RedditPost]] = []
    failures: list[str] = []
    cited = 0
    for project in projects:
        terms = project_list(project, "search_terms")
        topics = project_list(project, "topics")
        query = ", ".join((terms or topics or [project["slug"]])[:3])
        try:
            result = await reddit_web.search(query, scan_subreddits, max_results)
        except UpstreamError as exc:
            logger.warning(
                "hot_pulse: web search failed for %s: %s", project["slug"], exc
            )
            failures.append(str(exc))
            continue
        except Exception as exc:  # one project's failure must not end the run
            logger.exception("hot_pulse: web search crashed for %s", project["slug"])
            failures.append(type(exc).__name__)
            continue
        cited += result.cited
        found.extend((project, query, post) for post in result.posts)
    return found, cited, failures


async def _collect_web_pulse_candidates(
    brain_db,
    projects: list[dict],
    scan_subreddits: list[str],
    min_relevance: float,
    max_age_days: int,
    max_results: int,
    min_interval_minutes: int = 60,
) -> _WebPulse:
    """The pulse's candidates from web search, while Reddit is retired.

    One search per project (`_search_web_per_project`), at most once per
    `min_interval_minutes` and never while the balance floor holds (both
    read as held). The stored mark moves up first (reddit_web.advance);
    then threads more than `max_age_days` below today's estimated newest
    id, seen ones and ones under `min_relevance` drop out, and each thread
    goes to its best-matching project. A search that fails is counted, and
    when every search failed the run is an outage.
    """
    now = reddit_web.utcnow()
    held = await _web_search_hold(brain_db, now, min_interval_minutes)
    if held:
        return _WebPulse({}, held, failed_all=False, held=True)
    # Stamped before the searches: a failed search is billed too.
    brain_db.set_mark(reddit_web.LAST_SEARCH_MARK, now.isoformat())

    found, cited, failures = await _search_web_per_project(
        projects, scan_subreddits, max_results
    )

    stored = reddit_web.load_mark(brain_db.get_mark(reddit_web.NEWEST_MARK))
    mark = reddit_web.advance(stored, [post for _, _, post in found], now)
    if mark != stored:
        brain_db.set_mark(reddit_web.NEWEST_MARK, mark.dump())
    fresh_ids = {
        p.id
        for p in reddit_web.fresh([p for _, _, p in found], mark, now, max_age_days)
    }

    best_for_post: dict[str, tuple[dict, RedditPost, float, str]] = {}
    for project, query, post in found:
        slug = project["slug"]
        if post.id not in fresh_ids or brain_db.is_seen("reddit_pulse", post.id, slug):
            continue
        rel = post_picks._score_relevance(
            post, project_list(project, "topics"), project_list(project, "search_terms")
        )
        if rel < min_relevance:
            continue
        _keep_best_match(best_for_post, project, post, rel, query)

    threads = len({post.id for _, _, post in found})
    note = f"web search: {cited} pages, {threads} threads, {len(fresh_ids)} fresh"
    if found:
        # The newest thread's age against the estimate: a value that stays
        # well above zero run after run means the estimate runs fast.
        top = max((p for _, _, p in found), key=lambda p: reddit_web.id_value(p.id))
        age = reddit_web.days_below_estimate(top.id, mark, now)
        note += f", newest {age:.1f}d"
    if failures:
        note += f"; {len(failures)}/{len(projects)} searches failed: {failures[0]}"
    return _WebPulse(best_for_post, note, failed_all=len(failures) == len(projects))


def _cap_pulse_picks(
    best_for_post: dict[str, tuple[dict, RedditPost, float, str]],
    max_per_project: int,
) -> tuple[
    dict[str, list[tuple[RedditPost, float]]],
    dict[str, dict[str, list[tuple[RedditPost, float]]]],
]:
    """The capped picks per project, and the same picks grouped by category.

    Cap first, then render and mark seen from the same capped picks: a
    post that was cut must stay unseen so a later fire can surface it.

    `max_per_project` defaults to 25 — effectively uncapped for any
    realistic window. The operator wants every relevant post
    surfaced, not a top-3 truncation; on the rare cycle where many
    posts match, the cap prevents a runaway message.
    """
    by_project: dict[str, list[tuple[RedditPost, float]]] = {}
    for project, post, rel, query in best_for_post.values():
        by_project.setdefault(project["slug"], []).append((post, rel))
    for slug in list(by_project.keys()):
        by_project[slug].sort(key=post_picks._engagement_rank, reverse=True)
        by_project[slug] = by_project[slug][:max_per_project]

    # Group by project, then by category (the search query that
    # brought the post). Each project block in the digest renders one
    # subsection per category so the operator sees which area is
    # currently active.
    kept_ids = {
        slug: {post.id for post, _ in picks} for slug, picks in by_project.items()
    }
    by_project_by_category: dict[str, dict[str, list[tuple[RedditPost, float]]]] = {}
    for project, post, rel, query in best_for_post.values():
        if post.id in kept_ids.get(project["slug"], set()):
            by_project_by_category.setdefault(project["slug"], {}).setdefault(
                query, []
            ).append((post, rel))
    return by_project, by_project_by_category


def _render_pulse(
    projects: list[dict],
    by_project_by_category: dict[str, dict[str, list[tuple[RedditPost, float]]]],
    window: str,
) -> str:
    """The pulse message, with category buckets per project.

    Within each project block, picks subdivide by the search query that
    brought them back. Each pick is also tagged 📌 (literal phrase match,
    rel >= 1.0) or ◇ (semantic-only match via Reddit's search ranking,
    rel == 0.5) so the operator can tell precision tiers at a glance.

    The Telegram message uses the same 3-line per-pick rendering as
    the morning_digest. No comment-draft tasks are queued; the
    direct Reddit URL is enough for the operator to click through
    and write their own reply.
    """
    lines = [f"*Hot pulse — fresh posts (last {window})*", ""]
    for project in projects:
        slug = project["slug"]
        cat_map = by_project_by_category.get(slug, {})
        if not cat_map:
            continue
        topics = project_list(project, "topics")
        terms = project_list(project, "search_terms")
        lines.append(f"*{slug}* ({project['owner']}/{project['repo']})")
        # Sort categories by total pick count desc (most active first).
        sorted_cats = sorted(cat_map.items(), key=lambda kv: len(kv[1]), reverse=True)
        for category, cat_picks in sorted_cats:
            cat_picks_sorted = sorted(
                cat_picks, key=post_picks._engagement_rank, reverse=True
            )
            lines.append(f'  Category: "{category}"')
            for post, rel in cat_picks_sorted:
                tier = "📌" if rel >= 1.0 else "◇"
                pick_lines = _render_pick_lines(post, topics, terms, is_bonus=False)
                # Replace the bullet with our tier marker on line 0,
                # leave the facts/why lines alone.
                pick_lines[0] = pick_lines[0].replace("  • ", f"  • {tier} ", 1)
                lines.extend(pick_lines)
        lines.append("")
    return "\n".join(lines).strip()
