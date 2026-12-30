"""The morning digest: the daily multi-channel outreach report.

Not the top-level ``digest`` module, which buffers heartbeat lines. What
it shares with the hot pulse is in ``post_picks``; do not import ``pulse``.
"""

from __future__ import annotations

import logging
import statistics
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import reddit_search
import rundown
import telegram
import tenant_profile
from brain_db import project_list
from errors import describe
from generators import common, post_picks

if TYPE_CHECKING:
    from reddit_search import RedditPost

logger = logging.getLogger("clawrange.generators")


# A popular-bonus pick has at least this many points, however quiet its
# subreddit: new posts often have none, and twice a median of 0 is 0.
MIN_POPULAR_SCORE = 5


def _reddit_evidence(
    project: dict, post: RedditPost, is_bonus: bool, group: str
) -> rundown.Evidence:
    topics = project_list(project, "topics")
    terms = project_list(project, "search_terms")
    return rundown.Evidence(
        source="reddit",
        group=group,
        project=project["slug"],
        title=("★ " if is_bonus else "") + post.title,
        url=post.url,
        facts=post_picks._pick_facts(post, topics, terms, is_bonus),
        why=post_picks._comment_angle(post),
        score=post.score + post.comments,
    )


def _outreach_policy(profile_name: str | None = None) -> dict:
    """The profile's optional `outreach` block; {} when absent or broken."""
    try:
        return tenant_profile.load_profile(profile_name).raw.get("outreach") or {}
    except Exception as exc:
        logger.warning("morning_digest: outreach policy unavailable: %s", exc)
        return {}


async def morning_digest_generator(
    brain_db,
    project_slugs: list[str] | None = None,
    extra_subreddits: list[str] | None = None,
    top_per_project: int = 4,
    popularity_multiplier: float = 2.0,
    popular_bonus_cap: int = 2,
    schedule_id: str = "morning_digest",
    profile_name: str | None = None,
    **kwargs,
) -> None:
    """Deliver the daily outreach rundown to Telegram.

    The report combines Reddit picks (`_pick_reddit`) with the other channels
    from `rundown.gather_other_channels` (Hacker News, GitHub issues,
    web search), an LLM synthesis, per-source health, and the subreddit
    coverage report.

    Filters posts already surfaced for that project via scan_cache.
    Marks every delivered post as `seen` so tomorrow's digest won't
    repeat it. Each pick renders as a 3-line block in Telegram:
    title-with-link / facts / why-comment. No comment drafts are
    queued — the operator reads, taps the direct URL, and writes
    their own replies.
    """

    plan = post_picks._scan_plan(
        brain_db, project_slugs, extra_subreddits, "morning_digest"
    )
    if plan is None:
        return
    projects, _, _ = plan

    reddit = await _pick_reddit(
        brain_db, plan, top_per_project, popularity_multiplier, popular_bonus_cap
    )

    # Non-curated subs that crossed the auto-promote threshold since the
    # last digest. The report names them, and only a delivered report
    # promotes them: otherwise a failed send changes the project's list and
    # the owner is never told.
    promotions = _find_promotions(brain_db, projects)

    report, evidence, synthesis = await _compose_digest(
        brain_db, projects, reddit, promotions, profile_name
    )
    sent, total = await telegram.notify_long(report)

    # The status row is how "did it arrive?" gets answered later, so it
    # records delivery, not just that the cron fired.
    counts = (
        f"{len(evidence)} items, "
        f"{sum(len(v) for v in reddit.by_project.values())} reddit picks, "
        f"{len(promotions) if sent == total else 0} promoted, "
        f"synthesis {'ok' if synthesis else 'off'}"
    )
    status = common._delivery_status(sent, total, counts)
    common._record_status(brain_db, schedule_id, status)

    if sent < total:
        logger.warning("morning_digest: %s; not marking seen", status)
        return

    _mark_digest_delivered(
        brain_db,
        [p["slug"] for p in projects],
        reddit.by_project,
        reddit.emerging,
    )
    _promote_subreddits(brain_db, promotions)
    logger.info("morning_digest: %s", status)


@dataclass
class _RedditPicks:
    """What Reddit gave this digest, and how its searches went."""

    # Strict picks then bonus picks per project, as (post, is_bonus) pairs.
    by_project: dict[str, list[tuple[RedditPost, bool]]]
    # Picks from subreddits outside the project's list.
    emerging: dict[str, list[RedditPost]]
    health: reddit_search.SearchHealth


async def _pick_reddit(
    brain_db,
    plan: tuple[list[dict], list[str], dict[str, set[str]]],
    top_per_project: int,
    popularity_multiplier: float,
    popular_bonus_cap: int,
) -> _RedditPicks:
    """Search Reddit for the digest's picks. `plan` is `_scan_plan`'s.

    Two-tier Reddit picks per project:
    - Strict tier: posts whose title/snippet literally matches the
      project's topics or search_terms. Capped at top_per_project,
      ranked by relevance × (1 + log(max(score, 1))).
    - Popular bonus tier: posts in one of the project's own subreddits
      that lack a literal keyword hit but exceed an adaptive popularity
      threshold (popularity_multiplier × that subreddit's median score
      across this scan, and at least MIN_POPULAR_SCORE). Capped at
      popular_bonus_cap, ranked by raw score. Marked with a ★ prefix in
      the digest so the operator can tell them apart from strict picks.

    The adaptive threshold makes the bonus tier fair across busy and
    quiet subs: r/resumes' "popular" bar is far lower than
    r/ClaudeCode's, but each gets the same relative treatment.
    """
    projects, scan_subreddits, project_sub_sets = plan

    # One tally across every Reddit call this run, so the report can say
    # why Reddit came back empty instead of looking like a quiet day.
    health = reddit_search.SearchHealth()

    best_for_post, scores_by_sub = await _collect_digest_candidates(
        brain_db, projects, scan_subreddits, project_sub_sets, health
    )
    if not (reddit_search.retired() or (health.requests and not health.ok)):
        post_picks._record_impressions(brain_db, scan_subreddits, project_sub_sets)
    picks_by_project = _tier_digest_picks(
        projects,
        best_for_post,
        scores_by_sub,
        top_per_project,
        popularity_multiplier,
        popular_bonus_cap,
    )

    # Discovery pass: search across all of Reddit (no sub restriction)
    # for each project's first search term. Posts in non-curated subs
    # that match relevance get tagged emerging — surfaced in their own
    # 🆕 section AND, once delivered, recorded as hits in subreddit_stats
    # so they accumulate toward the auto-promote threshold (≥5 hits in 14d).
    emerging = await _discover_emerging(
        brain_db,
        projects,
        project_sub_sets,
        health=health,
        taken={p.id for picks in picks_by_project.values() for p, _ in picks},
    )
    return _RedditPicks(picks_by_project, emerging, health)


async def _compose_digest(
    brain_db,
    projects: list[dict],
    reddit: _RedditPicks,
    promotions: list[tuple[str, str]],
    profile_name: str | None,
) -> tuple[str, list[rundown.Evidence], str | None]:
    """Add the other channels and the synthesis to the Reddit picks.
    Returns the report, its evidence and the synthesis (None when off)."""
    # Evidence from every channel. Reddit picks keep their tiering; the
    # other channels degrade independently so one outage never empties
    # the report.
    evidence: list[rundown.Evidence] = []
    for project in projects:
        slug = project["slug"]
        for post, is_bonus in reddit.by_project.get(slug, []):
            evidence.append(_reddit_evidence(project, post, is_bonus, "Reddit"))
        for post in reddit.emerging.get(slug, []):
            evidence.append(_reddit_evidence(project, post, False, "🆕 Emerging subs"))
    policy = _outreach_policy(profile_name)
    other, statuses = await rundown.gather_other_channels(projects, policy)
    evidence = rundown.assign_refs(projects, evidence + other)
    statuses.insert(0, rundown.reddit_status(reddit.health))
    synthesis = await rundown.synthesize(projects, evidence, policy)

    report = rundown.build_report(
        projects=projects,
        evidence=evidence,
        statuses=statuses,
        synthesis=synthesis,
        coverage=_render_subreddit_report(brain_db, projects, promotions),
        now=datetime.now(UTC),
        policy=policy,
    )
    return report, evidence, synthesis


async def _collect_digest_candidates(
    brain_db,
    projects: list[dict],
    scan_subreddits: list[str],
    project_sub_sets: dict[str, set[str]],
    health: reddit_search.SearchHealth,
) -> tuple[dict[str, tuple[dict, RedditPost, float, bool]], dict[str, dict[str, int]]]:
    """Search each project's queries and route every unseen post to the
    project it fits best. Returns that best-fit map (post id to project,
    post, relevance, sub affinity) and the known scores per subreddit, by post id."""
    # Track all post scores per subreddit so we can compute adaptive
    # popularity thresholds (popularity_multiplier × median). By post id: a
    # post that several queries find is one sample.
    scores_by_sub: dict[str, dict[str, int]] = {}

    # Per-post-id best-fit map: rel + tiny sub-affinity bump for tiebreaks
    # so a sub-affinity-only post lands in the project that subscribes to
    # its subreddit, not one that doesn't.
    best_for_post: dict[str, tuple[dict, RedditPost, float, bool]] = {}

    for project in projects:
        slug = project["slug"]
        topics = project_list(project, "topics")
        terms = project_list(project, "search_terms")
        # Cap query fan-out: pick top 3 search terms (or fall back to
        # topics) so one run doesn't hammer the Reddit API.
        for query in rundown.queries(project, 3):
            try:
                posts = await reddit_search.search_subreddits(
                    query,
                    scan_subreddits,
                    since="24h",
                    sort="new",
                    limit_per_sub=15,
                    health=health,
                    # One health spans the run, so feeds are fetched once
                    # per subreddit and paced when JSON is refused.
                    feed_fallback=True,
                )
            except Exception as exc:
                logger.warning(
                    "morning_digest: search failed for %s/%s: %s", slug, query, exc
                )
                continue

            for post in posts:
                # Feed posts have no score; a median of zeros would make
                # every one of them a "popular" bonus pick.
                if post.engagement_known:
                    scores = scores_by_sub.setdefault(post.subreddit.lower(), {})
                    scores[post.id] = post.score
                if brain_db.is_seen("reddit_post", post.id, slug):
                    continue
                rel = post_picks._score_relevance(post, topics, terms)
                sub_affinity = post.subreddit.lower() in project_sub_sets[slug]
                # Skip posts with no signal at all (no keyword match and
                # not in this project's subreddit list).
                if rel <= 0 and not sub_affinity:
                    continue
                # Routing priority: rel dominates, sub-affinity is a small
                # tiebreak so e.g. an r/resumes post lands at the
                # project subscribed to r/resumes, not at another one
                # with the same rel == 0.
                priority = rel + (0.1 if sub_affinity else 0)
                prior = best_for_post.get(post.id)
                prior_priority = prior[2] + (0.1 if prior[3] else 0) if prior else -1.0
                if priority > prior_priority:
                    best_for_post[post.id] = (project, post, rel, sub_affinity)
    return best_for_post, scores_by_sub


def _tier_digest_picks(
    projects: list[dict],
    best_for_post: dict[str, tuple[dict, RedditPost, float, bool]],
    scores_by_sub: dict[str, dict[str, int]],
    top_per_project: int,
    popularity_multiplier: float,
    popular_bonus_cap: int,
) -> dict[str, list[tuple[RedditPost, bool]]]:
    """Each project's strict picks then its popular-bonus picks, as
    (post, is_bonus) pairs; is_bonus drives the ★ render."""
    # Adaptive popularity thresholds per subreddit. Need at least 3
    # samples for a stable median; otherwise no bonus picks from that sub.
    sub_thresholds: dict[str, float] = {
        sub: max(
            popularity_multiplier * statistics.median(scores.values()),
            MIN_POPULAR_SCORE,
        )
        for sub, scores in scores_by_sub.items()
        if len(scores) >= 3
    }

    # Group by project, separate strict (rel > 0) from popular-bonus
    # (rel == 0, sub-affinity, score >= adaptive threshold).
    strict_by_project: dict[str, list[tuple[RedditPost, float]]] = {}
    bonus_by_project: dict[str, list[tuple[RedditPost, float]]] = {}
    for project, post, rel, sub_affinity in best_for_post.values():
        slug = project["slug"]
        if rel > 0:
            strict_by_project.setdefault(slug, []).append((post, rel))
        elif sub_affinity:
            threshold = sub_thresholds.get(post.subreddit.lower())
            if threshold is not None and post.score >= threshold:
                bonus_by_project.setdefault(slug, []).append((post, rel))

    # Final picks per project: top_per_project strict, then up to
    # popular_bonus_cap bonus picks.
    picks_by_project: dict[str, list[tuple[RedditPost, bool]]] = {}
    for project in projects:
        slug = project["slug"]
        strict = strict_by_project.get(slug, [])
        strict.sort(key=post_picks._engagement_rank, reverse=True)
        bonus = bonus_by_project.get(slug, [])
        bonus.sort(key=lambda pr: pr[0].score, reverse=True)
        chosen = [(p, False) for p, _ in strict[:top_per_project]]
        chosen += [(p, True) for p, _ in bonus[:popular_bonus_cap]]
        if chosen:
            picks_by_project[slug] = chosen
    return picks_by_project


def _mark_digest_delivered(
    brain_db,
    slugs: list[str],
    picks_by_project: dict[str, list[tuple[RedditPost, bool]]],
    emerging_picks_by_project: dict[str, list[RedditPost]],
) -> None:
    """After a full delivery: never resurface these posts, and count their
    subreddits' hits toward curation and auto-promotion.
    """
    for slug, picks in picks_by_project.items():
        for post, _is_bonus in picks:
            common.mark_seen_everywhere(brain_db, "reddit_post", post.id, slugs)
            brain_db.record_subreddit_hit(post.subreddit, slug)
    for slug, emerging_posts in emerging_picks_by_project.items():
        for post in emerging_posts:
            common.mark_seen_everywhere(brain_db, "reddit_post", post.id, slugs)
            brain_db.record_subreddit_search(post.subreddit, slug, is_curated=False)
            brain_db.record_subreddit_hit(post.subreddit, slug)


async def _discover_emerging(
    brain_db,
    projects: list[dict],
    project_sub_sets: dict[str, set[str]],
    cap_per_project: int = 2,
    health: reddit_search.SearchHealth | None = None,
    taken: set[str] | None = None,
) -> dict[str, list[RedditPost]]:
    """Search /r/all for each project's first term; return posts in
    non-curated subreddits that pass the project's strict relevance
    filter, capped per project. Records nothing: the caller records the
    stat hits and marks the picks seen only after delivery, so a re-run
    never re-counts a post toward auto-promotion. Posts in `taken`, and ones
    an earlier project here took, are left out: a post appears once a report.
    """

    taken = set(taken or ())
    out: dict[str, list[RedditPost]] = {}
    for project in projects:
        slug = project["slug"]
        terms = project_list(project, "search_terms")
        topics = project_list(project, "topics")
        if not terms and not topics:
            continue
        query = (terms or topics)[0]
        try:
            all_posts = await reddit_search.search_all(
                query, since="24h", limit=15, health=health
            )
        except Exception as exc:
            logger.warning(
                "morning_digest: discovery search failed for %s/%s: %s",
                slug,
                query,
                describe(exc),
            )
            continue

        curated = project_sub_sets.get(slug, set())
        emerging: list[tuple[RedditPost, float]] = []
        for post in all_posts:
            sub_lower = post.subreddit.lower()
            if not sub_lower or sub_lower in curated:
                continue
            rel = post_picks._score_relevance(post, topics, terms)
            if rel <= 0:
                continue
            # Skip posts already surfaced in this digest or an earlier one.
            if post.id in taken or brain_db.is_seen("reddit_post", post.id, slug):
                continue
            emerging.append((post, rel))

        if emerging:
            emerging.sort(key=post_picks._engagement_rank, reverse=True)
            out[slug] = [p for p, _ in emerging[:cap_per_project]]
            taken.update(p.id for p in out[slug])
    return out


def _find_promotions(
    brain_db,
    projects: list[dict],
    min_hits: int = 5,
    window_days: int = 14,
) -> list[tuple[str, str]]:
    """(project_slug, subreddit) pairs of non-curated subs that crossed the
    (≥min_hits in window_days) threshold. Changes nothing."""
    found: list[tuple[str, str]] = []
    for project in projects:
        slug = project["slug"]
        listed = {s.lower() for s in project_list(project, "subreddits")}
        found += [
            (slug, c["subreddit"])
            for c in brain_db.find_promotion_candidates(
                slug, min_hits=min_hits, window_days=window_days
            )
            if c["subreddit"].lower() not in listed
        ]
    return found


def _promote_subreddits(brain_db, promotions: list[tuple[str, str]]) -> None:
    """Add each sub to its project's list and stamp the stats row
    promoted_at, so the next run treats it as curated."""
    for slug, sub in promotions:
        if brain_db.add_project_subreddit(slug, sub):
            brain_db.mark_subreddit_promoted(sub, slug)
            logger.info(
                "morning_digest: auto-promoted r/%s to %s subreddits", sub, slug
            )


def _render_subreddit_report(
    brain_db,
    projects: list[dict],
    newly_promoted: list[tuple[str, str]],
) -> str:
    """One-paragraph report on subreddit coverage: how many subs the
    digest searches across all projects, how many produced hits this
    cycle, top yields, and any newly auto-promoted (project, sub)
    pairs. Renders at the bottom of the morning_digest message."""
    all_subs: set[str] = set()
    for p in projects:
        for s in project_list(p, "subreddits"):
            all_subs.add(s.lower())
    for s in post_picks.digest_extra_subreddits():
        all_subs.add(s.lower())

    # Top yields across all projects (limit 5)
    top_rows: list[dict] = []
    for p in projects:
        rows = brain_db.list_subreddit_stats(project_slug=p["slug"], limit=20)
        for r in rows:
            if r["hits"] > 0:
                top_rows.append({**r, "project_slug": p["slug"]})
    top_rows.sort(key=lambda r: r["hits"], reverse=True)
    top_yields = top_rows[:5]

    parts = [
        "*Subreddit coverage report*",
        f"Tracking {len(all_subs)} subreddits across {len(projects)} projects.",
    ]
    if top_yields:
        yields_str = ", ".join(
            f"r/{r['subreddit']} → {r['project_slug']} ({r['hits']} hits)"
            for r in top_yields
        )
        parts.append(f"Top yield: {rundown._escape_md(yields_str)}.")
    if newly_promoted:
        promoted_str = ", ".join(f"r/{sub} → {slug}" for slug, sub in newly_promoted)
        parts.append(
            f"🆕 Newly promoted to curated: {rundown._escape_md(promoted_str)}. "
            f"These subs hit ≥5 relevant posts in the last 14 days "
            f"and are now part of the project's standing scan list."
        )
    else:
        parts.append(
            "No new subs promoted this cycle (auto-promote bar: "
            "≥5 relevant hits in 14d)."
        )
    return " ".join(parts)
