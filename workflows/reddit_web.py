"""Reddit threads found through web search, for when Reddit itself is retired.

Reddit refuses this stack's API and feed requests (TR-028), so the hot
pulse asks the proxy's search tier for pages under reddit.com instead
(TR-029). Nothing here calls Reddit: the search provider indexed the pages.

A search result has no score, comment count or post time, so freshness
comes from the post id. Reddit ids are base-36 counters that only grow, at
about IDS_PER_DAY a day. A stored mark (an id and when it was the newest
seen) gives an estimate of today's newest id: the mark plus the days since
times the rate. A post is fresh when its id is within the window below that
estimate. The mark only rises, never by more than the clock allows, so
neither old threads nor crafted ids can move the window far.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import llm_proxy
from errors import UpstreamError
from reddit_search import RedditPost

# About 1.47M posts a day, measured from post ids and their page ages
# (2025-2026). Only the window width depends on it.
IDS_PER_DAY = 1_470_000

# The scan cache forgets seen posts after 14 days
# (scheduler.SCAN_CACHE_MAX_AGE_DAYS). The window stays 4 days short of
# that to cover a rate error or index lag. It does not cover every case: an
# id well above today's estimate (up to `ceiling`) takes that much longer to
# leave the window, so a delivered thread can come back once its seen row is
# pruned if no later search moved the mark.
MAX_AGE_DAYS_CAP = 10

# brain_db.source_marks names: the newest post id seen (`<id> <iso time>`)
# and when the pulse last paid for its searches (an iso time).
NEWEST_MARK = "reddit_web_newest_id"
LAST_SEARCH_MARK = "reddit_web_last_search"

# A new high post id moves the mark only with a second thread this close
# below it, so one bad id in a search result cannot move it alone.
CORROBORATE_DAYS = 2

# How far above the mark a post id may be: RISE_MARGIN times the ids of
# the days since the mark, plus RISE_SLACK_DAYS. Covers a rate error and
# index lag; above it an id is not believed, so crafted ids can push the
# mark at most that far per run.
RISE_MARGIN = 1.5
RISE_SLACK_DAYS = 2

# The estimate counts this share of IDS_PER_DAY per elapsed day. The mark
# only rises to ids above the estimate, so a slow estimate is corrected by
# the next newer thread while a fast one never would be: lean slow.
ESTIMATE_LEAN = 0.8

# Cited page text kept as the post snippet: enough for keyword matching.
SNIPPET_CHARS = 2000

_THREAD_RE = re.compile(
    r"^https?://(?:www\.|old\.)?reddit\.com/r/([A-Za-z0-9_]+)/comments/([a-z0-9]{5,8})(?:[/?#]|$)",
    re.IGNORECASE,
)
_TITLE_SUFFIX_RE = re.compile(r"\s*:\s*r/[A-Za-z0-9_]+\s*$")


@dataclass
class WebSearchResult:
    """One web search: the threads found and how many pages were cited."""

    posts: list[RedditPost]
    cited: int


@dataclass(frozen=True)
class Mark:
    """A post id and the time it was the newest the pulse had seen."""

    id: str
    at: datetime

    def dump(self) -> str:
        return f"{self.id} {self.at.isoformat()}"

    @classmethod
    def parse(cls, value: str | None) -> Mark | None:
        """The mark stored as `dump()` wrote it, or None for anything else."""
        try:
            post_id, at = (value or "").split(" ", 1)
            id_value(post_id)
            when = datetime.fromisoformat(at)
        except ValueError:
            return None
        if when.tzinfo is None:
            return None
        return cls(post_id.lower(), when)


# A post id seen as the newest on 2026-12-13, the mark until a run stores
# one, so a first run measures freshness against the clock and not against
# whatever the search happened to return. Its time is the end of that day:
# a late time makes the estimate slow, which the first newer thread fixes.
SEED_MARK = Mark("1yhd92g", datetime(2026, 12, 14, tzinfo=UTC))


def utcnow() -> datetime:
    return datetime.now(UTC)


def load_mark(value: str | None) -> Mark:
    """The stored mark, or SEED_MARK when none is stored or it is older."""
    mark = Mark.parse(value)
    if mark is None or id_value(mark.id) < id_value(SEED_MARK.id):
        return SEED_MARK
    return mark


def configured() -> bool:
    """True when the proxy has a search tier and its API key is set."""
    search_cfg = llm_proxy.CONFIG.get("search")
    if not search_cfg:
        return False
    env_key = llm_proxy.CONFIG["providers"][search_cfg["provider"]]["env_key"]
    return bool(os.getenv(env_key, ""))


def id_value(post_id: str) -> int:
    return int(post_id, 36)


def post_from_citation(citation: dict) -> RedditPost | None:
    """A RedditPost for a cited Reddit thread page, or None for any other page.

    The URL is rebuilt from the subreddit and id, dropping the query
    strings and slugs search results carry. Engagement is unknown.
    """
    match = _THREAD_RE.match(citation.get("url") or "")
    if not match:
        return None
    sub, post_id = match.group(1), match.group(2).lower()
    title = _TITLE_SUFFIX_RE.sub("", (citation.get("title") or "").strip())
    content = (citation.get("content") or "").strip()
    return RedditPost(
        id=post_id,
        url=f"https://www.reddit.com/r/{sub}/comments/{post_id}/",
        title=title or "(untitled)",
        subreddit=sub,
        score=0,
        comments=0,
        created_utc="",
        snippet=content[:SNIPPET_CHARS] or None,
        engagement_known=False,
    )


def posts_from_citations(citations: list[dict]) -> list[RedditPost]:
    """Reddit threads among the citations, one per post id, first kept."""
    posts: dict[str, RedditPost] = {}
    for citation in citations:
        post = post_from_citation(citation)
        if post and post.id not in posts:
            posts[post.id] = post
    return list(posts.values())


def _elapsed_days(mark: Mark, now: datetime) -> float:
    return max((now - mark.at).total_seconds() / 86400, 0.0)


def estimated_newest(mark: Mark, now: datetime) -> int:
    """Today's newest post id as the mark and the clock put it, leaning slow."""
    days = _elapsed_days(mark, now) * ESTIMATE_LEAN
    return id_value(mark.id) + int(days * IDS_PER_DAY)


def ceiling(mark: Mark, now: datetime) -> int:
    """The highest post id believed at `now`; any id above it is bogus."""
    days = _elapsed_days(mark, now) * RISE_MARGIN + RISE_SLACK_DAYS
    return id_value(mark.id) + int(days * IDS_PER_DAY)


def fresh(
    posts: list[RedditPost], mark: Mark, now: datetime, max_age_days: int
) -> list[RedditPost]:
    """Posts within `max_age_days` below today's estimated newest id.

    An id above the ceiling is not a real post yet, so it is not fresh.
    """
    days = min(max_age_days, MAX_AGE_DAYS_CAP)
    floor = estimated_newest(mark, now) - days * IDS_PER_DAY
    top = ceiling(mark, now)
    return [p for p in posts if floor <= id_value(p.id) <= top]


def advance(mark: Mark, posts: list[RedditPost], now: datetime) -> Mark:
    """The mark, moved up to the newest believable, corroborated id in `posts`.

    An id moves the mark when it is above today's estimate, at or under
    the ceiling, and another thread's id is within CORROBORATE_DAYS below
    it. Otherwise the mark stays as it was, time included. Comparing with
    the estimate, not the stored id, means a move never lowers it: search
    results lag, and a days-old pair stamped "newest now" would pull the
    window back and drop today's threads above the ceiling.
    """
    top = ceiling(mark, now)
    by_value = {id_value(p.id): p.id for p in posts if id_value(p.id) <= top}
    values = sorted(by_value, reverse=True)
    floor = estimated_newest(mark, now)
    span = CORROBORATE_DAYS * IDS_PER_DAY
    for high, below in zip(values, values[1:], strict=False):
        if high <= floor:
            break
        if high - below <= span:
            return Mark(by_value[high], now)
    return mark


def days_below_estimate(post_id: str, mark: Mark, now: datetime) -> float:
    """How many days below today's estimate this id is; negative is above."""
    return (estimated_newest(mark, now) - id_value(post_id)) / IDS_PER_DAY


def site_filters(subreddits: list[str]) -> list[str]:
    """Search path filters for these subreddits, or all of Reddit."""
    subs = sorted({s.strip() for s in subreddits if s.strip()}, key=str.lower)
    return [f"reddit.com/r/{s}" for s in subs] or ["reddit.com"]


async def search(
    query: str,
    subreddits: list[str],
    max_results: int = 10,
    *,
    tier_name: str = llm_proxy.SITE_SEARCH_TIER,
) -> WebSearchResult:
    """Reddit threads a web search finds for `query` in `subreddits`.

    Raises UpstreamError when the search tier did not run or failed, or
    when it cited no page at all: the search was asked for Reddit pages
    and always returns some, so none means it is broken, not a quiet day.
    """
    citations = await llm_proxy.search_citations(
        f"Reddit threads: {query}",
        site_filters(subreddits),
        max_results,
        tier_name=tier_name,
    )
    if citations is None:
        cause = llm_proxy.tier_failure(tier_name) or "no answer"
        raise UpstreamError(f"web search failed ({cause})")
    if not citations:
        raise UpstreamError("web search cited no pages")
    return WebSearchResult(posts=posts_from_citations(citations), cited=len(citations))
