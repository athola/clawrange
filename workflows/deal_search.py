"""One-off deal search: any product, judged by the daily rundown's rules.

The rundown (`generators/homelab_jobs.py`) hunts the profile's fixed targets.
This searches for whatever was asked, through the same fetchers, title
matching, red flags and tiers. It only reads: nothing is recorded, so a
search never moves the rundown's price history or what it counts as seen.
"""

from __future__ import annotations

from collections.abc import Sequence
from statistics import median
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import deal_sources
import deals
from errors import UpstreamError
from rundown import SourceStatus

Source = Literal["ebay", "slickdeals"]
Condition = Literal["any", "new", "refurbished", "used"]
# The rundown's other two sources are homelab forums.
SOURCES: tuple[Source, ...] = ("ebay", "slickdeals")

# eBay condition ids. Books and media are graded 4000 to 6000, clothes 2990
# and 3010. "any" sends no filter: some categories carry no condition, and
# the red flags mark what is sold for parts (7000).
EBAY_CONDITION_IDS: dict[Condition, str] = {
    "any": "",
    "new": "1000|1500",
    "refurbished": "2000|2010|2020|2030|2500",
    "used": "2750|2990|3000|3010|4000|5000|6000",
}


def _target(
    query: str, great_price: float | None, exclude: Sequence[str]
) -> deals.WatchTarget:
    """The search as a watch target.

    Without a great price it holds a placeholder that judges nothing: the
    share of 0 keeps every price from reading as too good to be true.
    """
    return deals.WatchTarget(
        name=query,
        query=query,
        category="other",
        great_price=great_price or 1.0,
        exclude=list(exclude),
        too_good_share=deals.TOO_GOOD_OF_TARGET if great_price else 0.0,
    )


def _asked(listings: list[deals.Listing], target: deals.WatchTarget) -> list[float]:
    """What the listings without a red flag ask, shipping included."""
    totals = [x.total for x in listings if not deals.red_flags(x, target)]
    return [t for t in totals if t is not None]


def _link(listing: deals.Listing) -> str:
    """The item's own address: eBay's query string only tracks the click."""
    if listing.source != "eBay":
        return listing.url
    return urlunsplit(urlsplit(listing.url)._replace(query="", fragment=""))


def _row(
    listing: deals.Listing, target: deals.WatchTarget, judged: bool
) -> dict[str, Any]:
    deal = deals.classify(listing, target, None) if judged else None
    return {
        "source": listing.source,
        "title": listing.title,
        "total": listing.total,
        "price": listing.price,
        "shipping": listing.shipping,
        "shipping_unknown": listing.shipping_unknown,
        "condition": listing.condition,
        "seller_feedback": listing.seller_feedback,
        "location": listing.location,
        "posted": listing.posted,
        "url": _link(listing),
        "tier": deal.tier if deal else None,
        "red_flags": deals.red_flags(listing, target),
    }


def _source_row(status: SourceStatus) -> dict[str, Any]:
    row = {"name": status.name, "ok": status.ok, "detail": status.detail}
    return {**row, "fix": status.fix} if status.fix else row


async def search(
    query: str,
    *,
    great_price: float | None = None,
    condition: Condition = "any",
    exclude: Sequence[str] = (),
    sources: Sequence[Source] = SOURCES,
    limit: int = 10,
    ebay: dict | None = None,
) -> dict[str, Any]:
    """Listings whose title has every word of ``query``, cheapest first.

    Each is judged against ``great_price``. Without one, 20% under the median
    these listings ask stands in for it, once there are enough of them to
    make a market. Flagged listings come last and never count toward that
    median. ``ebay`` is the profile's `sources.ebay` block. Raises
    ``UpstreamError`` when no source answered.
    """
    options = {
        **(ebay or {}),
        "any_price": great_price is None,
        "conditions": EBAY_CONDITION_IDS[condition],
    }
    wanted = {s: options if s == "ebay" else {} for s in SOURCES if s in sources}
    target = _target(query, great_price, exclude)
    listings, statuses = await deal_sources.gather([target], wanted)
    if not any(s.ok for s in statuses):
        raise UpstreamError("; ".join(f"{s.name}: {s.detail}" for s in statuses))

    matched = [x for x in listings if deals.match_target(x, [target])]
    asked = _asked(matched, target)
    judged_by = "given" if great_price else None
    if not great_price and len(asked) >= deals.MIN_HISTORY_SAMPLES:
        share = deals.GREAT_UNDER_MEDIAN
        target = _target(query, round((1 - share) * median(asked), 2), exclude)
        judged_by = f"{share:.0%} under the median asked"

    rows = [_row(x, target, judged_by is not None) for x in matched]
    rows.sort(
        key=lambda r: (bool(r["red_flags"]), r["total"] is None, r["total"] or 0.0)
    )
    return {
        "query": query,
        "listings": rows[:limit],
        "found": len(listings),
        "matched": len(rows),
        "returned": len(rows[:limit]),
        "median_asked": round(median(asked), 2) if asked else None,
        "great_price": target.great_price if judged_by else None,
        "great_price_from": judged_by,
        "sources": [_source_row(s) for s in statuses],
    }
