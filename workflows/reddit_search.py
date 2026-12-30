"""Reddit search adapter — asyncpraw, else retired.

The one path that still works is Reddit's official API via asyncpraw
(script-app OAuth flow), which needs credentials Reddit now approves by
hand. Without them the source is retired: Reddit closed self-service
API keys in late 2025 and is ending RSS and keyless access, so every
search returns nothing without touching the network, `health.mode`
reads "retired", and callers report the source as retired rather than
as an outage.

REDDIT_PUBLIC_FALLBACK=1 brings back the old keyless path while it
lasts: Reddit's read-only JSON endpoint and, when that is refused
(HTTP 403 from many hosts), each subreddit's Atom feed read once per
run with topics matched locally; feeds carry no score or comment
counts.
"""

import asyncio
import html
import logging
import os
import re
import xml.etree.ElementTree as ET  # noqa: S405 - DTDs refused before parsing
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from pydantic import BaseModel

from errors import UpstreamError, describe

logger = logging.getLogger("clawrange.reddit")

# ─── Configuration ──────────────────────────────────────────────────


def _user_agent() -> str:
    return os.getenv("REDDIT_USER_AGENT", "clawrange-marketing-bot/0.1")


def _get_credentials() -> dict[str, str]:
    return {
        "client_id": os.getenv("REDDIT_CLIENT_ID", ""),
        "client_secret": os.getenv("REDDIT_CLIENT_SECRET", ""),
        "username": os.getenv("REDDIT_USERNAME", ""),
        "password": os.getenv("REDDIT_PASSWORD", ""),
        "user_agent": _user_agent(),
    }


def has_credentials() -> bool:
    creds = _get_credentials()
    return bool(
        creds["client_id"]
        and creds["client_secret"]
        and creds["username"]
        and creds["password"]
    )


async def is_configured() -> bool:
    return has_credentials()


RETIRED_REASON = (
    "Reddit source retired: no approved API credentials, and Reddit no "
    "longer serves keyless clients (set REDDIT_PUBLIC_FALLBACK=1 to try "
    "the old public feeds anyway)"
)


def retired() -> bool:
    """True when Reddit must not be called: no OAuth credentials and the
    keyless fallback not opted into."""
    if has_credentials():
        return False
    flag = os.getenv("REDDIT_PUBLIC_FALLBACK", "").strip().lower()
    return flag not in ("1", "true", "yes", "on")


class RedditRetired(UpstreamError):
    """Raised by callers that must say why Reddit gave them nothing."""

    def __init__(self) -> None:
        super().__init__(RETIRED_REASON)


# ─── Source health ──────────────────────────────────────────────────


@dataclass
class SearchHealth:
    """Per-run tally of Reddit request outcomes.

    Callers pass one instance through a run's searches so the report can
    say *why* it found nothing. After BLOCK_LIMIT blocks in a row (403, 429
    or a block page) the run stops calling Reddit (`tripped`) instead of
    spending minutes on requests that will be refused.
    """

    BLOCK_LIMIT = 3

    mode: str = ""
    # Set once keyless JSON is refused: the rest of the run reads feeds,
    # cached here per subreddit so each feed costs one request per run
    # (None: the feed could not be read this run).
    feed_mode: bool = False
    feeds: dict[str, list[Any] | None] = field(default_factory=dict)
    requests: int = 0
    ok: int = 0
    skipped: int = 0
    failures: Counter[str] = field(default_factory=Counter)
    _block_streak: int = field(default=0, init=False)

    def record(self, status: int | str) -> None:
        self.requests += 1
        if status == 200:
            self.ok += 1
            self._block_streak = 0
            return
        self.failures[str(status)] += 1
        if status in (403, 429):
            self._block_streak += 1

    def record_block_page(self) -> None:
        """A 200 that carried a page instead of data: refused, not served."""
        self.record("error")
        self._block_streak += 1

    @property
    def tripped(self) -> bool:
        return self._block_streak >= self.BLOCK_LIMIT

    def summary(self) -> str:
        parts = [f"{self.ok}/{self.requests} requests ok"]
        if self.failures:
            parts.append(
                ", ".join(f"{n}× HTTP {code}" for code, n in self.failures.items())
            )
        if self.skipped:
            parts.append(f"{self.skipped} skipped after repeated blocks")
        return f"{self.mode or 'reddit'}: " + "; ".join(parts)


async def get_retrying_429(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    health: SearchHealth,
    sleep: Callable[[float], Awaitable[Any]],
    backoff: float,
) -> httpx.Response:
    """GET `url`, retried once after `backoff` seconds when Reddit answers
    429. Transport errors propagate. A refusal lands on `health`; a 200 is
    the caller's to record, once it knows whether the body is data."""
    resp = await client.get(url, headers=headers)
    if resp.status_code == 429:
        health.record(429)
        await sleep(backoff)
        resp = await client.get(url, headers=headers)
    if resp.status_code != 200:
        health.record(resp.status_code)
    return resp


# ─── Models ──────────────────────────────────────────────────────────


class RedditPost(BaseModel):
    id: str
    url: str
    title: str
    subreddit: str
    score: int
    comments: int
    created_utc: str
    snippet: str | None = None
    # False for feed posts: score/comments are unknown, not zero.
    engagement_known: bool = True


# ─── Atom feed fallback ─────────────────────────────────────────────

FEED_URL = "https://www.reddit.com/r/{sub}/new/.rss?limit=100"
# Reddit serves feeds to browser-like agents it refuses JSON to.
# REDDIT_FEED_USER_AGENT overrides it.
FEED_USER_AGENT = (
    os.getenv("REDDIT_FEED_USER_AGENT", "").strip()
    or "Mozilla/5.0 (compatible; clawrange/0.1)"
)
FEED_PACE_S = 6.0
# Per-request timeout for the JSON search and feed clients.
HTTP_TIMEOUT_S = 15.0
_ATOM = {"a": "http://www.w3.org/2005/Atom"}
_sleep = asyncio.sleep  # patched in tests


def parse_feed_posts(xml_text: str, cutoff: datetime) -> list[RedditPost]:
    """Atom entries newer than `cutoff`, as posts with unknown engagement.

    Raises ValueError for a page that is not an Atom feed (Reddit's block
    page answers 200), so it never reads as an empty feed. Feeds are
    untrusted: any DOCTYPE/ENTITY declaration is refused too, which rules
    out entity-expansion attacks without an extra dependency.
    """
    if re.search(r"<!(DOCTYPE|ENTITY)", xml_text, re.IGNORECASE):
        raise ValueError("feed declares a DTD; refusing to parse")
    try:
        root = ET.fromstring(xml_text)  # noqa: S314 - DTDs refused above
    except ET.ParseError as exc:
        raise ValueError(f"feed unparseable: {exc}") from exc
    if root.tag != f"{{{_ATOM['a']}}}feed":
        raise ValueError("page is not an Atom feed")
    out: list[RedditPost] = []
    for entry in root.iter(f"{{{_ATOM['a']}}}entry"):
        raw_id = (entry.findtext("a:id", namespaces=_ATOM) or "").strip()
        when = entry.findtext("a:published", namespaces=_ATOM) or entry.findtext(
            "a:updated", namespaces=_ATOM
        )
        try:
            created = datetime.fromisoformat((when or "").strip())
        except ValueError:
            continue
        if not raw_id or created < cutoff:
            continue
        link = entry.find("a:link", _ATOM)
        category = entry.find("a:category", _ATOM)
        text = html.unescape(entry.findtext("a:content", namespaces=_ATOM) or "")
        body = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
        out.append(
            RedditPost(
                id=raw_id.removeprefix("t3_"),
                url=link.get("href", "") if link is not None else "",
                title=(entry.findtext("a:title", namespaces=_ATOM) or "").strip(),
                subreddit=category.get("term", "") if category is not None else "",
                score=0,
                comments=0,
                created_utc=created.astimezone(UTC).isoformat(),
                snippet=_snippet(body),
                engagement_known=False,
            )
        )
    return out


def _topic_matches(post: RedditPost, topic: str) -> bool:
    words = [w for w in topic.lower().split() if len(w) > 2]
    haystack = f"{post.title} {post.snippet or ''}".lower()
    return bool(words) and all(w in haystack for w in words)


async def _feed_search(
    client: httpx.AsyncClient,
    sub_name: str,
    topic: str,
    cutoff: datetime,
    health: "SearchHealth",
) -> list[RedditPost] | None:
    """Posts in one subreddit's feed that match the topic (cached per run).

    None when the feed could not be read (refused, failed, or skipped
    after repeated blocks), so the caller can tell it from an empty feed.
    """
    key = sub_name.lower()
    if key not in health.feeds:
        if health.tripped:
            health.skipped += 1
            return None
        if health.feeds:
            await _sleep(FEED_PACE_S)
        posts: list[RedditPost] | None = None
        try:
            resp = await get_retrying_429(
                client,
                FEED_URL.format(sub=sub_name),
                {"User-Agent": FEED_USER_AGENT},
                health,
                _sleep,
                FEED_PACE_S * 2,
            )
            if resp.status_code == 200:
                # Cache the whole feed; each call applies its own window.
                try:
                    posts = parse_feed_posts(
                        resp.text, datetime.min.replace(tzinfo=UTC)
                    )
                    health.record(200)
                except ValueError as exc:
                    logger.warning("Reddit feed r/%s: %s", sub_name, exc)
                    health.record_block_page()
            else:
                logger.warning(
                    "Reddit feed r/%s -> HTTP %d", sub_name, resp.status_code
                )
        except Exception as exc:
            logger.warning("Reddit feed r/%s failed: %s", sub_name, describe(exc))
            health.record("error")
        health.feeds[key] = posts
    cached = health.feeds[key]
    if cached is None:
        return None
    return [
        p
        for p in cached
        if datetime.fromisoformat(p.created_utc) >= cutoff and _topic_matches(p, topic)
    ]


# ─── Time Filter Parsing ────────────────────────────────────────────


# Reddit's time_filter buckets, by the hours each covers. The caller's exact
# window is applied client-side, so the search asks for the smallest bucket
# that holds it.
_BUCKETS = ((1, "hour"), (24, "day"), (168, "week"), (720, "month"), (8760, "year"))
SINCE_PATTERN = r"^([1-9][0-9]{0,3})([mhd])$"
_SINCE = re.compile(SINCE_PATTERN)
_UNIT_HOURS = {"m": 1 / 60, "h": 1.0, "d": 24.0}


def _parse_since_hours(since: str) -> float:
    """Duration ("15m", "24h", "90d"; m is minutes) -> hours.

    Raises ValueError for anything else: reading an unknown value as a week
    would answer a different question without saying so.
    """
    match = _SINCE.fullmatch(since)
    if not match:
        raise ValueError(f"since must look like 15m, 24h or 30d, not {since[:20]!r}")
    return int(match[1]) * _UNIT_HOURS[match[2]]


def _parse_since(since: str) -> str:
    """Duration string -> asyncpraw/Reddit time_filter value."""
    hours = _parse_since_hours(since)
    return next((name for top, name in _BUCKETS if hours <= top), "all")


def _cutoff(since: str) -> datetime:
    return datetime.now(UTC) - timedelta(hours=_parse_since_hours(since))


def _snippet(text: str | None) -> str | None:
    """First 200 chars of a post body, '...' when truncated, None if empty."""
    text = text or ""
    return text[:200] + "..." if len(text) > 200 else (text or None)


def _posts_from_json(
    found: list[dict], cutoff: datetime, seen: set[str], default_sub: str = ""
) -> list[RedditPost]:
    """The new posts among search.json children. One with fields of the wrong
    type is skipped: it must not lose the others."""
    posts: list[RedditPost] = []
    for data in found:
        try:
            post = _post_from_json(data, cutoff, seen, default_sub)
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            logger.warning("Reddit post skipped: %s", describe(exc))
            continue
        if post is not None:
            posts.append(post)
    return posts


def _post_from_json(
    d: dict, cutoff: datetime, seen: set[str], default_sub: str = ""
) -> RedditPost | None:
    """A search.json child as a RedditPost; None if seen, idless or too old."""
    pid = d.get("id")
    if not pid or pid in seen:
        return None
    seen.add(pid)
    created = datetime.fromtimestamp(d.get("created_utc", 0) or 0, tz=UTC)
    if created < cutoff:
        return None
    permalink = d.get("permalink") or ""
    return RedditPost(
        id=pid,
        url=f"https://reddit.com{permalink}" if permalink else d.get("url", ""),
        title=d.get("title", ""),
        subreddit=d.get("subreddit", default_sub),
        score=int(d.get("score", 0) or 0),
        comments=int(d.get("num_comments", 0) or 0),
        created_utc=created.isoformat(),
        snippet=_snippet(d.get("selftext")),
    )


def _post_from_praw(post: Any, cutoff: datetime, seen: set[str]) -> RedditPost | None:
    """An asyncpraw submission as a RedditPost; None if seen or too old."""
    if post.id in seen:
        return None
    seen.add(post.id)

    created = datetime.fromtimestamp(post.created_utc, tz=UTC)
    if created < cutoff:
        return None

    return RedditPost(
        id=post.id,
        url=f"https://reddit.com/r/{post.subreddit}/comments/{post.id}",
        title=post.title,
        subreddit=str(post.subreddit),
        score=post.score,
        comments=post.num_comments,
        created_utc=created.isoformat(),
        snippet=_snippet(post.selftext),
    )


def _add_unique(results: list[RedditPost], seen: set[str], posts) -> None:
    for post in posts:
        if post.id not in seen:
            seen.add(post.id)
            results.append(post)


# ─── Search ──────────────────────────────────────────────────────────


async def search_subreddits(
    topic: str,
    subreddits: list[str],
    since: str = "7d",
    sort: str = "new",
    limit_per_sub: int = 25,
    health: SearchHealth | None = None,
    feed_fallback: bool = False,
) -> list[RedditPost]:
    """Search multiple subreddits for posts matching a topic.

    `feed_fallback` lets a keyless run switch to subreddit Atom feeds when
    search JSON is refused. Opt-in, and only useful with one `health`
    shared across a run's searches: the feed cache and pacing live there,
    so a caller without one would re-probe and re-fetch on every call.

    Returns deduplicated results sorted by score descending. Uses the
    OAuth script-app flow when REDDIT_CLIENT_ID/SECRET/USERNAME/PASSWORD
    are all set. Without them it returns [] at once with `health.mode`
    "retired" (see `retired()`), unless REDDIT_PUBLIC_FALLBACK opts back
    into Reddit's public JSON endpoint.

    A subreddit that fails is logged and tallied in `health`; the call
    still returns what the others found. Raises UpstreamError when no
    subreddit could be searched at all, so an outage never reads as a
    quiet day. Zero matches from a successful search is a plain [].
    """
    health = health if health is not None else SearchHealth()
    if retired():
        health.mode = "retired"
        return []
    if not await is_configured():
        logger.info("Reddit OAuth not configured — using public JSON fallback")
        return await _public_search(
            topic, subreddits, since, sort, limit_per_sub, health, feed_fallback
        )

    return await _oauth_search(topic, subreddits, since, sort, limit_per_sub, health)


def _raise_if_blind(looked: int, failed: int, health: SearchHealth) -> None:
    """Raise when a call tried subreddits and could read none of them."""
    if failed and not looked:
        raise UpstreamError(f"Reddit search failed: {health.summary()}")


async def _oauth_search(
    topic: str,
    subreddits: list[str],
    since: str,
    sort: str,
    limit_per_sub: int,
    health: SearchHealth,
) -> list[RedditPost]:
    """`search_subreddits` through Reddit's official API (script-app OAuth)."""
    health.mode = "oauth"
    try:
        import asyncpraw
    except ImportError as exc:
        logger.warning("asyncpraw not installed; Reddit OAuth search unavailable")
        health.record("error")
        msg = "Reddit search unavailable: asyncpraw not installed"
        raise UpstreamError(msg) from exc

    creds = _get_credentials()
    time_filter = _parse_since(since)
    cutoff = _cutoff(since)

    seen_ids: set[str] = set()
    results: list[RedditPost] = []
    looked = failed = 0

    try:
        reddit = asyncpraw.Reddit(
            client_id=creds["client_id"],
            client_secret=creds["client_secret"],
            username=creds["username"],
            password=creds["password"],
            user_agent=creds["user_agent"],
        )

        for sub_name in subreddits:
            try:
                subreddit = await reddit.subreddit(sub_name)
                async for post in subreddit.search(
                    topic, sort=sort, time_filter=time_filter, limit=limit_per_sub
                ):
                    found = _post_from_praw(post, cutoff, seen_ids)
                    if found is not None:
                        results.append(found)
                health.record(200)
                looked += 1
            except Exception as exc:
                logger.warning(
                    "Reddit search failed for r/%s: %s", sub_name, describe(exc)
                )
                health.record(getattr(exc, "status_code", None) or "error")
                failed += 1
                continue
    except Exception as exc:
        logger.warning("Reddit API error: %s", describe(exc))
        health.record("error")
        raise UpstreamError(f"Reddit API error: {describe(exc)}") from exc
    try:
        await reddit.close()
    except Exception as exc:  # the searches already ran; keep their results
        logger.warning("Reddit client close failed: %s", describe(exc))

    _raise_if_blind(looked, failed, health)
    results.sort(key=lambda p: p.score, reverse=True)
    return results


def _listing(resp: httpx.Response) -> list[dict]:
    """The posts in a search.json reply; ValueError when it is not a listing."""
    try:
        # An error object ({"error": 403}) has no children: never an empty day.
        children = resp.json()["data"]["children"]
        posts = [child.get("data") or {} for child in children]
    except (LookupError, TypeError, AttributeError) as exc:
        raise ValueError("not a Reddit listing") from exc
    if not isinstance(children, list) or not all(isinstance(p, dict) for p in posts):
        raise ValueError("not a Reddit listing")
    return posts


async def _request_all_search(
    topic: str,
    sort: str,
    time_filter: str,
    limit: int,
    health: SearchHealth,
) -> list[dict]:
    """The posts found in all of Reddit; UpstreamError without an answer."""
    async with httpx.AsyncClient(
        headers={"User-Agent": _user_agent()},
        timeout=HTTP_TIMEOUT_S,
    ) as client:
        try:
            resp = await client.get(
                "https://www.reddit.com/search.json",
                params={
                    "q": topic,
                    "sort": sort,
                    "t": time_filter,
                    "limit": str(limit),
                },
            )
        except Exception as exc:
            logger.warning("Reddit all-search '%s' failed: %s", topic, describe(exc))
            health.record("error")
            raise UpstreamError(f"Reddit all-search failed: {describe(exc)}") from exc
        if resp.status_code != 200:
            health.record(resp.status_code)
            logger.warning("Reddit all-search '%s' -> HTTP %d", topic, resp.status_code)
            raise UpstreamError(f"Reddit all-search: HTTP {resp.status_code}")
        try:
            found = _listing(resp)
        except ValueError as exc:
            health.record_block_page()
            logger.warning("Reddit all-search '%s': bad JSON: %s", topic, exc)
            raise UpstreamError(
                f"Reddit all-search: bad JSON: {describe(exc)}"
            ) from exc
        health.record(200)
        return found


async def search_all(
    topic: str,
    since: str = "24h",
    sort: str = "new",
    limit: int = 25,
    health: SearchHealth | None = None,
) -> list[RedditPost]:
    """Search across all of Reddit (no subreddit restriction).

    Used for tangential/emerging-sub discovery: find posts matching a
    topic regardless of which subreddit they appear in. Combined with
    the project's `subreddits` curated list, this surfaces posts in
    non-curated subs that the curated scan would have missed.

    With OAuth credentials this searches r/all through the official API;
    otherwise it reads the keyless endpoint, subject to the same ~30
    req/min anonymous rate limit as `_public_search`.

    Raises UpstreamError when the request fails or the run's `health` has
    tripped. In feed mode it returns [] by design (counted as skipped):
    there is no feed for all of Reddit.
    """
    health = health if health is not None else SearchHealth()
    if retired():
        health.mode = "retired"
        return []
    time_filter = _parse_since(since)
    cutoff = _cutoff(since)

    configured = await is_configured()
    health.mode = health.mode or ("oauth" if configured else "public")
    if health.tripped:
        health.skipped += 1
        raise UpstreamError(f"Reddit all-search skipped: {health.summary()}")
    if configured:
        return await _oauth_search(topic, ["all"], since, sort, limit, health)
    # Feed mode has no all-of-Reddit equivalent short of one request
    # per topic, which the anonymous rate limit cannot afford.
    if health.feed_mode:
        health.skipped += 1
        return []

    found = await _request_all_search(topic, sort, time_filter, limit, health)
    results = _posts_from_json(found, cutoff, set())
    results.sort(key=lambda p: p.score, reverse=True)
    return results


@dataclass
class _KeylessSearch:
    """One `_public_search` call: what it looks for and what it has found."""

    client: httpx.AsyncClient
    topic: str
    cutoff: datetime
    health: SearchHealth
    results: list[RedditPost] = field(default_factory=list)
    seen_ids: set[str] = field(default_factory=set)
    # Per call, not per run: one health spans many calls.
    looked: int = 0
    failed: int = 0

    async def read_feed(self, sub_name: str) -> None:
        """Add the subreddit's matching posts from its Atom feed."""
        feed = await _feed_search(
            self.client, sub_name, self.topic, self.cutoff, self.health
        )
        if feed is None:
            self.failed += 1
        else:
            self.looked += 1
            _add_unique(self.results, self.seen_ids, feed)

    async def read_json(
        self, sub_name: str, params: dict[str, str], feed_fallback: bool
    ) -> None:
        """Add the subreddit's posts from search.json, or from its feed when
        that is refused and `feed_fallback` allows the switch."""
        url = f"https://www.reddit.com/r/{sub_name}/search.json"
        try:
            resp = await self.client.get(url, params=params)
            if resp.status_code != 200:
                self.health.record(resp.status_code)
            if resp.status_code == 403 and feed_fallback:
                # Keyless JSON refused: switch the run to feeds and
                # stop probing JSON, which only feeds the block streak.
                logger.info("Reddit JSON refused; switching to feeds")
                self.health.feed_mode, self.health.mode = True, "rss"
                self.health._block_streak = 0
                await self.read_feed(sub_name)
                return
            if resp.status_code != 200:
                logger.warning(
                    "Reddit public search r/%s '%s' -> HTTP %d",
                    sub_name,
                    self.topic,
                    resp.status_code,
                )
                self.failed += 1
                return
        except Exception as exc:
            logger.warning(
                "Reddit public search r/%s failed: %s", sub_name, describe(exc)
            )
            self.health.record("error")
            self.failed += 1
            return
        try:
            found = _listing(resp)
        except ValueError as exc:
            logger.warning("Reddit public search r/%s: %s", sub_name, describe(exc))
            self.health.record_block_page()
            self.failed += 1
            return

        self.health.record(200)
        self.looked += 1
        self.results += _posts_from_json(found, self.cutoff, self.seen_ids, sub_name)


async def _public_search(
    topic: str,
    subreddits: list[str],
    since: str,
    sort: str,
    limit_per_sub: int,
    health: SearchHealth,
    feed_fallback: bool = False,
) -> list[RedditPost]:
    """Unauthenticated read-only fallback via Reddit's public JSON API.

    No OAuth required — only a non-default User-Agent (Reddit blocks
    requests using the httpx default UA). Subject to Reddit's stricter
    anonymous rate limit (~30 req/min), so the OAuth path is preferred
    when the operator wires REDDIT_CLIENT_ID/SECRET/USERNAME/PASSWORD.
    """
    if retired():
        health.mode = "retired"
        return []
    time_filter = _parse_since(since)
    cutoff = _cutoff(since)

    if not health.feed_mode:
        health.mode = "public"

    async with httpx.AsyncClient(
        headers={"User-Agent": _user_agent()},
        timeout=HTTP_TIMEOUT_S,
    ) as client:
        search = _KeylessSearch(client, topic, cutoff, health)
        params = {
            "q": topic,
            "restrict_sr": "1",
            "sort": sort,
            "t": time_filter,
            "limit": str(limit_per_sub),
        }
        for sub_name in subreddits:
            if health.feed_mode:
                await search.read_feed(sub_name)
            elif health.tripped:
                health.skipped += 1
                search.failed += 1
            else:
                await search.read_json(sub_name, params, feed_fallback)

    _raise_if_blind(search.looked, search.failed, health)
    search.results.sort(key=lambda p: p.score, reverse=True)
    return search.results
