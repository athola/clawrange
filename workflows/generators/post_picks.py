"""Choosing and describing Reddit posts, shared by the morning digest and
the hot pulse: the scan plan, relevance, ranking and the facts line.

It builds no message and sends nothing. Do not import ``morning`` or
``pulse`` here; both import this module.
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING

import rundown
import tenant_profile
from brain_db import project_list
from generators import common

if TYPE_CHECKING:
    from reddit_search import RedditPost

logger = logging.getLogger("clawrange.generators")


def _engagement_rank(pick: tuple[RedditPost, float]) -> float:
    """Sort key for (post, relevance): relevance scaled by log engagement."""
    post, rel = pick
    return rel * (1 + math.log(max(post.score, 1)))


def digest_extra_subreddits() -> list[str]:
    """Subreddits added to every digest/pulse scan even when no tracked
    project subscribes to them: the profile's
    `reddit.digest_extra_subreddits` (tenant data, empty by default)."""
    profile = tenant_profile.active_profile()
    reddit = (profile.raw.get("reddit") or {}) if profile else {}
    return [str(s) for s in reddit.get("digest_extra_subreddits") or []]


def _matched_keywords(
    post: RedditPost, topics: list[str], terms: list[str]
) -> list[str]:
    """Return up to two project keywords/terms that literally appear
    in the post's title or snippet, search_terms first since they
    were curated as queries (higher signal than topic tags)."""
    haystack = (post.title + " " + (post.snippet or "")).lower()
    matches: list[str] = []
    for t in list(terms) + list(topics):
        t_norm = t.lower().strip()
        if t_norm and t_norm in haystack and t_norm not in (m.lower() for m in matches):
            matches.append(t)
            if len(matches) >= 2:
                break
    return matches


def _comment_angle(post: RedditPost) -> str:
    """One-line 'why we should comment' framing based on engagement."""
    if not post.engagement_known:
        return "engagement unknown — open it to judge"
    return rundown.engagement_angle(post.comments)


def _pick_facts(
    post: RedditPost, topics: list[str], terms: list[str], is_bonus: bool
) -> str:
    """Engagement plus the reason the post matched, on one line."""
    matches = _matched_keywords(post, topics, terms)
    if matches:
        match_text = "matched " + " + ".join(f'"{m}"' for m in matches)
    elif is_bonus:
        match_text = "sub-affinity bonus"
    else:
        match_text = "search match"
    if not post.engagement_known:
        return f"r/{post.subreddit} · engagement unknown · {match_text}"
    return (
        f"r/{post.subreddit} · {post.score} pts · "
        f"{post.comments} comments · {match_text}"
    )


def _score_relevance(post: RedditPost, topics: list[str], terms: list[str]) -> float:
    """Keyword-overlap relevance: title + snippet vs project topics/terms."""
    return rundown.relevance(post.title + " " + (post.snippet or ""), topics, terms)


def _scan_plan(
    brain_db, project_slugs, extra_subreddits, tag: str
) -> tuple[list[dict], list[str], dict[str, set[str]]] | None:
    """Shared setup for the Reddit digest generators.

    Returns ``(projects, scan_subreddits, project_sub_sets)`` or None when no
    tracked project matches. ``scan_subreddits`` is the union of every
    project's subreddits plus the extras; ``project_sub_sets`` holds each
    project's lowercased subreddits for case-insensitive affinity checks.
    """
    projects = common._tracked_projects(brain_db, project_slugs)
    if not projects:
        logger.info("%s: no tracked projects, skipping", tag)
        return None
    extras = (
        list(extra_subreddits)
        if extra_subreddits is not None
        else digest_extra_subreddits()
    )
    project_sub_sets = {
        p["slug"]: {s.lower() for s in project_list(p, "subreddits")} for p in projects
    }
    scan_subreddits = sorted(
        set(extras) | {s for p in projects for s in project_list(p, "subreddits")}
    )
    return projects, scan_subreddits, project_sub_sets


def _record_impressions(
    brain_db, scan_subreddits: list[str], project_sub_sets: dict[str, set[str]]
) -> None:
    """One search impression per (subreddit, project) pair, the denominator
    of the stats table's hit rate. Call it only when a search got an answer:
    a run that asked nothing would lower every rate."""
    brain_db.record_subreddit_searches(
        [
            (sub, slug, sub.lower() in subs)
            for slug, subs in project_sub_sets.items()
            for sub in scan_subreddits
        ]
    )
