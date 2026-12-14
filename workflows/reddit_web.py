"""Reddit threads found through web search, for when Reddit itself is retired.

Reddit refuses this stack's API and feed requests (TR-028), so the hot
pulse asks the proxy's search tier for pages under reddit.com instead
(TR-029). Nothing here calls Reddit: the search provider indexed the pages.

A search result has no score, comment count or post time, so freshness
comes from the post id. Reddit ids are base-36 counters that only grow:
a post is kept when its id is within a window below the newest id any run
has returned. IDS_PER_DAY only sets how wide that window is, so a wrong
rate changes the window, never where it ends.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

import llm_proxy
from errors import UpstreamError
from reddit_search import RedditPost

# About 1.47M posts a day, measured from post ids and their page ages
# (2025-2026). Only the window width depends on it.
IDS_PER_DAY = 1_470_000

# The scan cache forgets seen posts after 14 days
# (brain_db.SCAN_CACHE_MAX_AGE_DAYS), so a wider window would let a
# delivered thread come back once its seen mark is pruned.
MAX_AGE_DAYS_CAP = 14

# brain_db.source_marks name for the newest post id seen.
NEWEST_MARK = "reddit_web_newest_id"

# A new high post id moves the mark only with a second thread this close
# below it, so one bad id in a search result cannot make every real
# thread look old.
CORROBORATE_DAYS = 2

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


def fresh(
    posts: list[RedditPost], newest_id: str, max_age_days: int
) -> list[RedditPost]:
    """Posts whose id is within `max_age_days` of ids below `newest_id`."""
    days = min(max_age_days, MAX_AGE_DAYS_CAP)
    floor = id_value(newest_id) - days * IDS_PER_DAY
    return [p for p in posts if id_value(p.id) >= floor]


def newest(current: str | None, posts: list[RedditPost]) -> str | None:
    """The stored mark, moved up to the newest corroborated id in `posts`.

    An id above the mark counts only when another thread's id is within
    CORROBORATE_DAYS below it. Without a stored mark and with no
    corroborated id the result is None, and nothing is judged fresh.
    """
    by_value = {id_value(p.id): p.id for p in posts}
    values = sorted(by_value, reverse=True)
    floor = id_value(current) if current else -1
    span = CORROBORATE_DAYS * IDS_PER_DAY
    for high, below in zip(values, values[1:], strict=False):
        if high <= floor:
            break
        if high - below <= span:
            return by_value[high]
    return current


def site_filters(subreddits: list[str]) -> list[str]:
    """Search path filters for these subreddits, or all of Reddit."""
    subs = sorted({s.strip() for s in subreddits if s.strip()}, key=str.lower)
    return [f"reddit.com/r/{s}" for s in subs] or ["reddit.com"]


async def search(
    query: str, subreddits: list[str], max_results: int = 10
) -> WebSearchResult:
    """Reddit threads a web search finds for `query` in `subreddits`.

    Raises UpstreamError when the search tier did not run or failed, or
    when it cited no page at all: the search was asked for Reddit pages
    and always returns some, so none means it is broken, not a quiet day.
    """
    citations = await llm_proxy.search_citations(
        f"Reddit threads: {query}", site_filters(subreddits), max_results
    )
    if citations is None:
        cause = llm_proxy.describe_last_failure() or "no answer"
        raise UpstreamError(f"web search failed ({cause})")
    if not citations:
        raise UpstreamError("web search cited no pages")
    return WebSearchResult(posts=posts_from_citations(citations), cited=len(citations))
