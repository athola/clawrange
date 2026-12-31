"""``GET /deals/search``: one-off deal search, for the Claude connector.

Bearer-only, like every route ``auth.is_public`` does not name. The eBay
keys stay in this service: a caller sees listings and whether each source
answered. Titles are the sellers' words, so a reader treats them as data.
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request

import deal_search
from errors import UpstreamError

router = APIRouter(tags=["deals"])


def _ebay_settings(request: Request) -> dict:
    """The marketplace, currency and country the daily rundown uses."""
    profile = getattr(request.app.state, "profile", None)
    block = (profile.raw.get("homelab_deals") if profile else None) or {}
    return (block.get("sources") or {}).get("ebay") or {}


@router.get("/deals/search")
async def search_deals(
    request: Request,
    # eBay cuts a query off at 100 characters. Titles are matched on letters
    # and digits, so a query without any could never match.
    query: Annotated[str, Query(min_length=2, max_length=100, pattern="[A-Za-z0-9]")],
    great_price: Annotated[float | None, Query(gt=0, le=1_000_000)] = None,
    condition: deal_search.Condition = "any",
    exclude: Annotated[list[str], Query(max_length=20)] = [],
    sources: Annotated[list[deal_search.Source], Query(min_length=1)] = list(
        deal_search.SOURCES
    ),
    limit: Annotated[int, Query(ge=1, le=25)] = 10,
) -> dict:
    """Listings for any product, judged as the daily rundown judges its own.

    502 when no source answered, never an empty 200. A source that failed
    beside one that worked is named in ``sources``.
    """
    try:
        return await deal_search.search(
            query,
            great_price=great_price,
            condition=condition,
            exclude=exclude,
            sources=sources,
            limit=limit,
            ebay=_ebay_settings(request),
        )
    except UpstreamError as exc:
        raise HTTPException(
            status_code=502, detail=f"deal search failed: {exc}"
        ) from exc
