"""Homelab deal sources: turn feeds and APIs into `deals.Listing`s.

Verified 2026-09-26: Slickdeals search RSS and the ServeTheHome "Great
Deals" RSS answer without auth. Reddit is read only with approved API
credentials, or through its Atom feeds when REDDIT_PUBLIC_FALLBACK=1 opts
in (it refuses most keyless requests, see TR-028); without either nothing
is requested.
The eBay Browse API needs free developer keys (EBAY_CLIENT_ID/SECRET);
without them the source reports itself as not configured.

Skipped for now: reseller Shopify JSON (Cloudflare 403), PCPartPicker
(403), Apple refurb (HTML only), LabGopher (unreachable), eBay search RSS
(retired).
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus

import httpx

import reddit_search
from deals import Listing, WatchTarget, parse_price, prices_in
from errors import describe
from reddit_search import SearchHealth
from rundown import SourceStatus, reddit_status

logger = logging.getLogger("clawrange.deal_sources")

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) clawrange-deals/0.1"
SOURCE_TIMEOUT_S = 20.0  # per request, shared by every deal source in a run
SLICKDEALS_RSS = (
    "https://slickdeals.net/newsearch.php?q={q}&searcharea=deals&searchin=first&rss=1"
)
STH_GREAT_DEALS_RSS = (
    "https://forums.servethehome.com/index.php?forums/great-deals.8/index.rss"
)
REDDIT_NEW_RSS = "https://www.reddit.com/r/{sub}/new/.rss?limit=100"
EBAY_TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
EBAY_SCOPE = "https://api.ebay.com/oauth/api_scope"
# New, open-box, refurbished grades, used. Excludes 7000 (for parts).
EBAY_CONDITIONS = "1000|1500|2000|2010|2020|2030|2500|2750|3000"
# Search up to this multiple of the great price so history sees the market.
EBAY_PRICE_CEILING = 1.3

_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "content": "http://purl.org/rss/1.0/modules/content/",
}
_TAG_RE = re.compile(r"<[^>]+>")

Sleep = Callable[[float], Awaitable[None]]


class NotConfigured(RuntimeError):
    """A source that needs credentials the operator has not set."""


# ─── Feeds ───────────────────────────────────────────────────────────


def _strip_html(text: str) -> str:
    return html.unescape(_TAG_RE.sub(" ", html.unescape(text or ""))).strip()


def _price_from(title: str, body: str) -> float | None:
    """Title price first; a body price only when the body names exactly one.

    Sale posts often list several items with prices in the body, and the
    first amount may belong to a different item than the one we matched.
    """
    return parse_price(title if prices_in(title) else body)


def _posted(date: str | None) -> str:
    """An RSS date (RFC 822) as ISO 8601; empty when missing or malformed."""
    try:
        return parsedate_to_datetime(date or "").isoformat()
    except ValueError:
        return ""


def parse_feed(xml_text: str, source: str) -> list[Listing]:
    """Parse RSS 2.0 items or Atom entries into listings.

    Feeds are untrusted input. Legitimate RSS/Atom never needs a DTD, so any
    DOCTYPE or ENTITY declaration is refused before parsing, which rules out
    entity-expansion attacks without an extra dependency.
    """
    if re.search(r"<!(DOCTYPE|ENTITY)", xml_text, re.IGNORECASE):
        raise ValueError("feed declares a DTD; refusing to parse")
    try:
        root = ET.fromstring(xml_text)  # noqa: S314 - DTDs rejected above
    except ET.ParseError as exc:
        raise ValueError(f"feed unparseable: {exc}") from exc
    if root.tag not in ("rss", f"{{{_NS['atom']}}}feed"):
        # A block page can be well-formed; it must not read as an empty feed.
        raise ValueError("page is not a feed")
    out: list[Listing] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        body = _strip_html(
            item.findtext("content:encoded", namespaces=_NS)
            or item.findtext("description")
            or ""
        )
        link = (item.findtext("link") or "").strip()
        out.append(
            Listing(
                source=source,
                listing_id=(item.findtext("guid") or link).strip(),
                title=title,
                url=link,
                price=_price_from(title, body),
                posted=_posted(item.findtext("pubDate")),
            )
        )
    for entry in root.iter(f"{{{_NS['atom']}}}entry"):
        title = (entry.findtext("atom:title", namespaces=_NS) or "").strip()
        body = _strip_html(entry.findtext("atom:content", namespaces=_NS) or "")
        link_el = entry.find("atom:link", _NS)
        link = link_el.get("href", "") if link_el is not None else ""
        out.append(
            Listing(
                source=source,
                listing_id=(entry.findtext("atom:id", namespaces=_NS) or link).strip(),
                title=title,
                url=link,
                price=_price_from(title, body),
            )
        )
    return out


async def _get_feed(client: httpx.AsyncClient, url: str) -> str:
    resp = await client.get(url, headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    return resp.text


async def fetch_slickdeals(
    client: httpx.AsyncClient,
    targets: list[WatchTarget],
    pace: float = 1.0,
    _sleep: Sleep | None = None,
    failed: list[str] | None = None,
) -> list[Listing]:
    """One search feed per target; raises only if every query fails.

    Queries that failed are appended to ``failed`` so the caller can report
    a partial outage.
    """
    sleep = _sleep or asyncio.sleep
    failed = failed if failed is not None else []
    out: list[Listing] = []
    for i, t in enumerate(targets):
        if i and pace:
            await sleep(pace)
        try:
            text = await _get_feed(client, SLICKDEALS_RSS.format(q=quote_plus(t.query)))
            out.extend(parse_feed(text, "Slickdeals"))
        except Exception as exc:
            failed.append(t.query)
            logger.warning("deals: slickdeals '%s' failed: %s", t.query, describe(exc))
    if targets and len(failed) == len(targets):
        raise RuntimeError(f"all {len(failed)} Slickdeals queries failed")
    return out


async def fetch_servethehome(
    client: httpx.AsyncClient, targets: list[WatchTarget], **_: object
) -> list[Listing]:
    return parse_feed(await _get_feed(client, STH_GREAT_DEALS_RSS), "ServeTheHome")


# ─── Reddit ──────────────────────────────────────────────────────────


async def _reddit_oauth_new(
    subreddits: list[str], health: SearchHealth
) -> list[Listing]:
    import asyncpraw

    creds = reddit_search._get_credentials()
    health.mode = "oauth"
    out: list[Listing] = []
    reddit = asyncpraw.Reddit(
        client_id=creds["client_id"],
        client_secret=creds["client_secret"],
        username=creds["username"],
        password=creds["password"],
        user_agent=creds["user_agent"],
    )
    try:
        for sub in subreddits:
            try:
                subreddit = await reddit.subreddit(sub)
                async for post in subreddit.new(limit=100):
                    body = post.selftext or ""
                    out.append(
                        Listing(
                            source=f"r/{sub}",
                            listing_id=post.id,
                            title=post.title,
                            url=f"https://www.reddit.com{post.permalink}",
                            price=_price_from(post.title, body),
                        )
                    )
                health.record(200)
            except Exception as exc:
                logger.warning("deals: reddit r/%s failed: %s", sub, describe(exc))
                health.record(getattr(exc, "status_code", None) or "error")
    finally:
        await reddit.close()
    return out


async def fetch_reddit(
    client: httpx.AsyncClient,
    subreddits: list[str],
    pace: float = 6.0,
    _sleep: Sleep | None = None,
) -> tuple[list[Listing], SourceStatus]:
    """Newest posts from sale subreddits: through OAuth when configured,
    through Atom feeds with REDDIT_PUBLIC_FALLBACK=1, else none (retired).

    Returns its own status because Reddit health (403/429 counts and the
    OAuth fix) is richer than "worked / raised".
    """
    sleep = _sleep or asyncio.sleep
    health = SearchHealth()
    if await reddit_search.is_configured():
        return await _reddit_oauth_new(subreddits, health), reddit_status(health)
    if reddit_search.retired():
        health.mode = "retired"
        return [], reddit_status(health)

    health.mode = "rss"
    out: list[Listing] = []
    for i, sub in enumerate(subreddits):
        if i and pace:
            await sleep(pace)
        url = REDDIT_NEW_RSS.format(sub=sub)
        # One bad sub (timeout, malformed feed) must not drop the others.
        try:
            resp = await reddit_search.get_retrying_429(
                client, url, {"User-Agent": USER_AGENT}, health, sleep, pace * 2
            )
        except Exception as exc:
            logger.warning("deals: reddit r/%s feed failed: %r", sub, exc)
            health.record("error")
            continue
        if resp.status_code != 200:
            continue
        try:
            out.extend(parse_feed(resp.text, f"r/{sub}"))
            health.record(200)
        except ValueError as exc:
            logger.warning("deals: reddit r/%s: %s", sub, exc)
            health.record_block_page()
    return out, reddit_status(health)


# ─── eBay Browse API ─────────────────────────────────────────────────


async def _ebay_token(client: httpx.AsyncClient) -> str:
    cid = os.getenv("EBAY_CLIENT_ID", "")
    secret = os.getenv("EBAY_CLIENT_SECRET", "")
    if not (cid and secret):
        raise NotConfigured("EBAY_CLIENT_ID/EBAY_CLIENT_SECRET not set")
    resp = await client.post(
        EBAY_TOKEN_URL,
        auth=(cid, secret),
        data={"grant_type": "client_credentials", "scope": EBAY_SCOPE},
    )
    if resp.status_code in (400, 401, 403):
        raise NotConfigured(f"eBay token request rejected (HTTP {resp.status_code})")
    resp.raise_for_status()
    return resp.json()["access_token"]


def _ebay_listing(item: dict) -> Listing | None:
    # Multi-variation listings ("RTX 3060 3070 3080 3090") show the cheapest
    # variant's price, which says nothing about the matched model.
    if item.get("itemGroupType"):
        return None
    try:
        price = float(item["price"]["value"])
    except (KeyError, TypeError, ValueError):
        return None
    shipping = None
    opts = item.get("shippingOptions") or []
    if opts and (opts[0].get("shippingCost") or {}).get("value") is not None:
        try:
            shipping = float(opts[0]["shippingCost"]["value"])
        except (TypeError, ValueError):
            shipping = None  # unknown shipping beats losing the listing
    return Listing(
        source="eBay",
        listing_id=item.get("itemId", ""),
        title=item.get("title", ""),
        url=item.get("itemWebUrl", ""),
        price=price,
        shipping=shipping,
        shipping_itemized=True,
        condition=item.get("condition", ""),
        seller_feedback=(item.get("seller") or {}).get("feedbackScore"),
        location=(item.get("itemLocation") or {}).get("country", ""),
    )


# eBay search can be scoped to one category per target via the profile's
# `sources.ebay.categories` (target category -> eBay category id, see the
# Taxonomy API). Keyword search alone matches toys and seals for
# model-number queries; unmapped categories stay unscoped.


async def fetch_ebay(
    client: httpx.AsyncClient,
    targets: list[WatchTarget],
    pace: float = 1.0,
    _sleep: Sleep | None = None,
    config: dict | None = None,
    failed: list[str] | None = None,
) -> list[Listing]:
    """Fixed-price and auction listings per target, excluding for-parts.

    The price window runs from the too-good-to-be-true floor to 130% of the
    great price, so the history median sees the normal market, not only
    bargains. `config` is the profile's `sources.ebay` block: `marketplace`
    (default EBAY_US), `currency` (USD) and `delivery_country` (US). A one-off
    search (`deal_search`) also sets `any_price` (no price window) and
    `conditions` (eBay condition ids; "" for every condition).
    A target whose request fails is skipped and its query appended to
    `failed` (when given); credential rejections still abort the source.
    """
    cfg = config or {}
    currency = cfg.get("currency") or "USD"
    country = cfg.get("delivery_country") or "US"
    conditions = cfg.get("conditions", EBAY_CONDITIONS)
    sleep = _sleep or asyncio.sleep
    token = await _ebay_token(client)
    headers = {
        "Authorization": f"Bearer {token}",
        "X-EBAY-C-MARKETPLACE-ID": cfg.get("marketplace") or "EBAY_US",
    }
    out: list[Listing] = []
    for i, t in enumerate(targets):
        if i and pace:
            await sleep(pace)
        filters = []
        if not cfg.get("any_price"):
            lo = t.too_good_floor
            hi = EBAY_PRICE_CEILING * t.great_price
            filters.append(f"price:[{lo:.0f}..{hi:.0f}],priceCurrency:{currency}")
        if conditions:
            filters.append(f"conditionIds:{{{conditions}}}")
        filters.append(f"deliveryCountry:{country}")
        params = {"q": t.query, "limit": "50", "filter": ",".join(filters)}
        if t.ebay_category:
            params["category_ids"] = t.ebay_category
        try:
            resp = await client.get(EBAY_SEARCH_URL, headers=headers, params=params)
            if resp.status_code in (401, 403):
                raise NotConfigured(f"eBay search rejected (HTTP {resp.status_code})")
            if resp.status_code != 200:
                logger.warning("deals: ebay '%s' -> HTTP %d", t.query, resp.status_code)
                if failed is not None:
                    failed.append(t.query)
                continue
            items = resp.json().get("itemSummaries") or []
        except NotConfigured:
            raise
        except Exception as exc:
            logger.warning("deals: ebay '%s' failed: %r", t.query, exc)
            if failed is not None:
                failed.append(t.query)
            continue
        for item in items:
            try:
                listing = _ebay_listing(item)
            except Exception as exc:  # one odd item must not drop the target
                logger.warning("deals: ebay item skipped: %r", exc)
                continue
            if listing is not None:
                out.append(listing)
    return out


# ─── Orchestration ───────────────────────────────────────────────────

EBAY_FIX = (
    "Create a free eBay developer keyset (Production) at "
    "https://developer.ebay.com/my/keys, set EBAY_CLIENT_ID and "
    "EBAY_CLIENT_SECRET in .env, then restart workflows."
)

# (config key, display name, fetcher name). Fetchers are looked up at call
# time so tests can patch them.
_SIMPLE_SOURCES = (
    ("ebay", "eBay", "fetch_ebay"),
    ("slickdeals", "Slickdeals", "fetch_slickdeals"),
    ("servethehome", "ServeTheHome", "fetch_servethehome"),
)


async def gather(
    targets: list[WatchTarget], sources: dict, pace: float = 1.0
) -> tuple[list[Listing], list[SourceStatus]]:
    """Poll every configured source, isolating failures per source."""
    listings: list[Listing] = []
    statuses: list[SourceStatus] = []
    async with httpx.AsyncClient(
        timeout=SOURCE_TIMEOUT_S, follow_redirects=True
    ) as client:
        for key, name, fn_name in _SIMPLE_SOURCES:
            if key not in sources:
                continue
            fn = globals()[fn_name]
            try:
                kwargs: dict = {}
                failed: list[str] = []
                if key == "ebay":
                    kwargs = {"config": sources.get(key) or {}, "failed": failed}
                elif key == "slickdeals":
                    kwargs = {"failed": failed}
                found = await fn(client, targets, pace=pace, **kwargs)
                if failed and len(failed) >= len(targets):
                    raise RuntimeError(f"all {len(targets)} target searches failed")
                listings.extend(found)
                detail = f"{len(found)} listings"
                if failed:
                    detail += f" ({len(failed)}/{len(targets)} targets failed)"
                statuses.append(SourceStatus(name, True, detail))
            except NotConfigured as exc:
                statuses.append(SourceStatus(name, False, str(exc), EBAY_FIX))
            except Exception as exc:
                logger.warning("deals: %s failed: %r", name, exc)
                statuses.append(
                    SourceStatus(name, False, f"failed: {describe(exc)}"[:120])
                )
        if "reddit" in sources:
            subs = list((sources.get("reddit") or {}).get("subreddits") or [])
            try:
                found, status = await fetch_reddit(client, subs, pace=pace * 6)
                listings.extend(found)
                status.detail += f" · {len(found)} posts"
                statuses.append(status)
            except Exception as exc:
                logger.warning("deals: reddit failed: %r", exc)
                statuses.append(
                    SourceStatus("Reddit", False, f"failed: {describe(exc)}"[:120])
                )

    unique: dict[tuple[str, str], Listing] = {}
    for listing in listings:
        unique.setdefault((listing.source, listing.listing_id), listing)
    return list(unique.values()), statuses
