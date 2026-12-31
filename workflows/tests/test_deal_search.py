"""Tests for the one-off deal search behind ``GET /deals/search``."""

import asyncio
import json

import httpx
import pytest

import deal_search
import deal_sources
import deals
from errors import UpstreamError

SECRET = "ebay-secret-value"


def _item(n, title, price, shipping="0.00", **extra):
    item = {
        "itemId": f"v1|{n}|0",
        "title": title,
        "price": {"value": str(price), "currency": "USD"},
        "condition": "New",
        "seller": {"feedbackScore": 100},
        "itemWebUrl": f"https://www.ebay.com/itm/{n}?_skw=x&amdata=long",
        "itemLocation": {"country": "US"},
        **extra,
    }
    if shipping is not None:
        item["shippingOptions"] = [{"shippingCost": {"value": shipping}}]
    return item


def _feed(*posts):
    items = "".join(
        f"<item><title>{title}</title><link>https://slickdeals.net/f/{i}</link>"
        f"<guid>sd-{i}</guid><pubDate>{date}</pubDate></item>"
        for i, (title, date) in enumerate(posts)
    )
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{items}</channel></rss>'


@pytest.fixture
def web(monkeypatch):
    """Answers eBay and Slickdeals; tests set the items and read the requests."""
    monkeypatch.setenv("EBAY_CLIENT_ID", "id")
    monkeypatch.setenv("EBAY_CLIENT_SECRET", SECRET)

    class Web:
        items: list = []
        feed = _feed()
        ebay_status = 200
        feed_status = 200
        requests: list = []

        def handler(self, request):
            self.requests.append(request)
            if request.url.host == "slickdeals.net":
                return httpx.Response(self.feed_status, text=self.feed)
            if request.url.path.endswith("/oauth2/token"):
                return httpx.Response(200, json={"access_token": "app-token"})
            return httpx.Response(self.ebay_status, json={"itemSummaries": self.items})

        @property
        def ebay_params(self):
            [request] = [r for r in self.requests if r.url.path.endswith("/search")]
            return dict(request.url.params)

    web = Web()
    web.requests = []
    client = httpx.AsyncClient
    transport = httpx.MockTransport(web.handler)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport))
    return web


def _search(query="camping tent", **kw):
    return asyncio.run(deal_search.search(query, **kw))


def test_a_listing_comes_back_with_its_whole_price_and_link(web):
    web.items = [_item(1, "Camping Tent 4p", 900, "50.00")]
    out = _search(great_price=1000, sources=["ebay"])
    [listing] = out["listings"]
    assert listing == {
        "source": "eBay",
        "title": "Camping Tent 4p",
        "total": 950.0,
        "price": 900.0,
        "shipping": 50.0,
        "shipping_unknown": False,
        "condition": "New",
        "seller_feedback": 100,
        "location": "US",
        "posted": "",
        "url": "https://www.ebay.com/itm/1",
        "tier": "great",
        "red_flags": [],
    }


def test_a_great_price_sets_the_price_window_and_the_tiers(web):
    web.items = [
        _item(1, "Camping tent", 1100),
        _item(2, "Camping tent", 990),
        _item(3, "Camping tent", 700),
    ]
    out = _search(great_price=1000, sources=["ebay"])
    assert "price:[500..1300]" in web.ebay_params["filter"]
    assert [(x["total"], x["tier"]) for x in out["listings"]] == [
        (700.0, "insane"),
        (990.0, "great"),
        (1100.0, None),
    ]
    assert out["great_price"] == 1000
    assert out["great_price_from"] == "given"


def test_without_a_great_price_the_listings_set_it(web):
    prices = [100, 100, 100, 100, 100, 100, 100, 75, 30]
    web.items = [_item(i, "Camping tent", p) for i, p in enumerate(prices)]
    out = _search(sources=["ebay"])
    assert "price:" not in web.ebay_params.get("filter", "")
    assert out["median_asked"] == 100
    assert out["great_price"] == 80
    assert out["great_price_from"] == "20% under the median asked"
    by_total = {x["total"]: x for x in out["listings"]}
    assert by_total[75.0]["tier"] == "great"
    assert by_total[100.0]["tier"] is None
    assert "too good to be true" in by_total[30.0]["red_flags"][0]


def test_a_few_listings_are_no_market_to_judge_against(web):
    web.items = [_item(i, "Camping tent", p) for i, p in enumerate([10, 100, 100, 100])]
    out = _search(sources=["ebay"])
    assert out["great_price"] is None
    assert out["great_price_from"] is None
    assert {x["tier"] for x in out["listings"]} == {None}
    assert not any(x["red_flags"] for x in out["listings"])


def test_a_broken_item_neither_leads_nor_moves_the_median(web):
    broken = [
        _item(i, "Camping tent", 20, condition="For parts or not working")
        for i in range(20, 40)
    ]
    web.items = [_item(i, "Camping tent", 100) for i in range(9)] + broken
    out = _search(sources=["ebay"], limit=25)
    assert out["median_asked"] == 100
    assert not out["listings"][0]["red_flags"]
    assert "for parts" in out["listings"][-1]["red_flags"]


def test_other_products_and_excluded_words_are_left_out(web):
    web.items = [
        _item(1, "Camping tent 4p", 900),
        _item(2, "Cover for Camping tent", 40),
        _item(3, "Camping tent footprint", 90),
        _item(4, "Camping pillow", 50),
    ]
    out = _search(sources=["ebay"], exclude=["footprint"])
    assert [x["title"] for x in out["listings"]] == ["Camping tent 4p"]
    assert (out["found"], out["matched"], out["returned"]) == (4, 1, 1)


def test_a_query_with_for_in_it_still_matches(web):
    web.items = [_item(1, "Wheels for Thule stroller", 40)]
    out = _search("wheels for thule stroller", sources=["ebay"])
    assert out["matched"] == 1


@pytest.mark.parametrize(
    ("condition", "ids"),
    [
        ("new", "conditionIds:{1000|1500}"),
        ("refurbished", "conditionIds:{2000|2010|2020|2030|2500}"),
        ("used", "conditionIds:{2750|2990|3000|3010|4000|5000|6000}"),
    ],
)
def test_a_condition_narrows_the_ebay_search(web, condition, ids):
    _search(condition=condition, sources=["ebay"])
    assert ids in web.ebay_params["filter"]


def test_any_condition_leaves_no_kind_of_listing_out(web):
    """Books are graded 4000 to 6000 and antiques carry no condition at all,
    so the rundown's list of hardware conditions would hide them."""
    _search(sources=["ebay"])
    assert "conditionIds" not in web.ebay_params["filter"]


def test_the_profile_picks_the_ebay_marketplace(web):
    ebay = {"marketplace": "EBAY_CA", "currency": "CAD", "delivery_country": "CA"}
    _search(great_price=100, sources=["ebay"], ebay=ebay)
    assert "priceCurrency:CAD" in web.ebay_params["filter"]
    assert "deliveryCountry:CA" in web.ebay_params["filter"]
    [request] = [r for r in web.requests if r.url.path.endswith("/search")]
    assert request.headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_CA"


def test_slickdeals_posts_carry_their_date(web):
    web.feed = _feed(
        ("Camping Tent 4p $799", "Tue, 29 Dec 2026 10:00:00 +0000"),
        ("Camping Tent sale", "not a date"),
    )
    out = _search(sources=["slickdeals"])
    dated, undated = out["listings"]
    assert dated["posted"] == "2026-12-29T10:00:00+00:00"
    assert (dated["total"], dated["shipping_unknown"]) == (799.0, False)
    assert dated["url"] == "https://slickdeals.net/f/0"
    # No price in the post: still worth a click, listed after the priced ones.
    assert (undated["total"], undated["posted"]) == (None, "")


def test_only_the_asked_sources_are_read(web):
    _search(sources=["slickdeals"])
    assert {r.url.host for r in web.requests} == {"slickdeals.net"}


def test_one_failed_source_is_named_beside_the_other_results(web, monkeypatch):
    monkeypatch.delenv("EBAY_CLIENT_ID")
    web.feed = _feed(("Camping Tent $799", ""))
    out = _search()
    assert out["matched"] == 1
    ebay, slickdeals = out["sources"]
    assert (ebay["name"], ebay["ok"]) == ("eBay", False)
    assert "developer.ebay.com" in ebay["fix"]
    assert (slickdeals["name"], slickdeals["ok"]) == ("Slickdeals", True)
    assert "fix" not in slickdeals


def test_no_source_answering_is_an_error_not_an_empty_result(web):
    web.ebay_status = web.feed_status = 500
    with pytest.raises(UpstreamError, match="eBay.*Slickdeals"):
        _search()


def test_the_ebay_keys_and_token_never_reach_the_result(web):
    web.items = [_item(1, "Camping tent", 900)]
    text = json.dumps(_search())
    assert SECRET not in text
    assert "app-token" not in text


def test_the_limit_keeps_the_cheapest(web):
    web.items = [_item(i, "Camping tent", 100 - i) for i in range(20)]
    out = _search(sources=["ebay"], limit=3)
    assert [x["total"] for x in out["listings"]] == [81.0, 82.0, 83.0]
    assert (out["matched"], out["returned"]) == (20, 3)


def test_the_daily_rundown_still_searches_as_before(web):
    """No option set: the hardware conditions and the price window stay."""
    target = deals.WatchTarget("RTX 3090", "rtx 3090", "gpu", 750.0)

    async def run():
        async with httpx.AsyncClient() as client:
            await deal_sources.fetch_ebay(client, [target], pace=0)

    asyncio.run(run())
    assert web.ebay_params["filter"] == (
        "price:[375..975],priceCurrency:USD,"
        "conditionIds:{1000|1500|2000|2010|2020|2030|2500|2750|3000},"
        "deliveryCountry:US"
    )
