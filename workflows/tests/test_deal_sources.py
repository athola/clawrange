"""Tests for homelab deal source adapters (feeds, Reddit, eBay Browse)."""

import httpx
import pytest

import deal_sources
from deals import WatchTarget
from tests.helpers import DEAL_ATOM, mock_client

RTX3090 = WatchTarget(
    name="RTX 3090 24GB", query="rtx 3090", category="gpu", great_price=750.0
)

RSS = """<?xml version="1.0"?>
<rss version="2.0"
     xmlns:content="http://purl.org/rss/1.0/modules/content/">
<channel>
<item>
  <title>EVGA RTX 3090 FTW3 24GB $649.99 + Free Shipping</title>
  <link>https://slickdeals.net/f/1</link>
  <guid>sd-1</guid>
  <description>&lt;p&gt;Great card&lt;/p&gt;</description>
</item>
<item>
  <title>Dell R740 barebones</title>
  <link>https://forums.servethehome.com/t/2</link>
  <guid>sth-2</guid>
  <content:encoded>&lt;p&gt;Asking &lt;b&gt;$450&lt;/b&gt; shipped
  &lt;/p&gt;</content:encoded>
</item>
<item>
  <title>Mixed lot</title>
  <link>https://forums.servethehome.com/t/3</link>
  <guid>sth-3</guid>
  <description>RTX 3090 $700, RTX 4090 $1500</description>
</item>
</channel>
</rss>"""


class TestParseFeed:
    def test_rss_title_price_and_ids(self):
        items = deal_sources.parse_feed(RSS, "slickdeals")
        assert items[0].price == 649.99
        assert items[0].listing_id == "sd-1"
        assert items[0].url == "https://slickdeals.net/f/1"

    def test_body_price_used_when_title_has_none(self):
        items = deal_sources.parse_feed(RSS, "servethehome")
        assert items[1].price == 450.0

    def test_ambiguous_body_prices_leave_price_unset(self):
        items = deal_sources.parse_feed(RSS, "servethehome")
        assert items[2].price is None

    def test_atom_entries(self):
        [item] = deal_sources.parse_feed(DEAL_ATOM, "r/homelabsales")
        assert item.price == 680.0
        assert item.listing_id == "t3_abc123"
        assert item.url.startswith("https://www.reddit.com/r/homelabsales/")


class TestRedditFeeds:
    @pytest.mark.asyncio
    async def test_retries_once_on_429_then_reports_health(self, monkeypatch):
        monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429)
            return httpx.Response(200, text=DEAL_ATOM)

        async with mock_client(handler) as client:
            listings, status = await deal_sources.fetch_reddit(
                client, ["homelabsales"], pace=0
            )
        assert len(listings) == 1
        assert status.ok
        assert "429" in status.detail
        assert "REDDIT_PUBLIC_FALLBACK" in status.fix


class TestEbay:
    @pytest.mark.asyncio
    async def test_not_configured_raises_with_signup_fix(self, monkeypatch):
        monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
        monkeypatch.delenv("EBAY_CLIENT_SECRET", raising=False)
        async with mock_client(lambda r: httpx.Response(500)) as client:
            with pytest.raises(deal_sources.NotConfigured):
                await deal_sources.fetch_ebay(client, [RTX3090], pace=0)

    @pytest.mark.asyncio
    async def test_token_then_search_maps_items(self, monkeypatch):
        monkeypatch.setenv("EBAY_CLIENT_ID", "id")
        monkeypatch.setenv("EBAY_CLIENT_SECRET", "secret")
        seen: dict = {}

        def handler(request):
            if request.url.path.endswith("/oauth2/token"):
                assert request.headers["Authorization"].startswith("Basic ")
                return httpx.Response(200, json={"access_token": "tok"})
            seen["params"] = dict(request.url.params)
            seen["auth"] = request.headers["Authorization"]
            seen["mkt"] = request.headers["X-EBAY-C-MARKETPLACE-ID"]
            return httpx.Response(
                200,
                json={
                    "itemSummaries": [
                        {
                            "itemId": "v1|123|0",
                            "title": "NVIDIA RTX 3090 24GB",
                            "price": {"value": "640.00", "currency": "USD"},
                            "shippingOptions": [{"shippingCost": {"value": "25.00"}}],
                            "condition": "Used",
                            "seller": {"feedbackScore": 812},
                            "itemWebUrl": "https://www.ebay.com/itm/123",
                            "itemLocation": {"country": "US"},
                        }
                    ]
                },
            )

        async with mock_client(handler) as client:
            [item] = await deal_sources.fetch_ebay(client, [RTX3090], pace=0)

        assert seen["auth"] == "Bearer tok"
        assert seen["mkt"] == "EBAY_US"
        assert seen["params"]["q"] == "rtx 3090"
        assert "price:[" in seen["params"]["filter"]
        assert "conditionIds" in seen["params"]["filter"]
        assert (item.price, item.shipping, item.seller_feedback) == (640.0, 25.0, 812)
        assert item.source == "eBay"

    @pytest.mark.asyncio
    async def test_search_is_scoped_to_the_target_category(self, monkeypatch):
        # 2026-11-14 dry run: unscoped searches for "mi50" and "ms-01"
        # returned microscope objectives, mechanical seals and toys; the
        # Graphics/Video Cards and PC Desktops categories cut them out.
        # The mapping is profile config; unmapped categories stay unscoped.
        monkeypatch.setenv("EBAY_CLIENT_ID", "id")
        monkeypatch.setenv("EBAY_CLIENT_SECRET", "secret")
        seen: list = []

        def handler(request):
            if request.url.path.endswith("/oauth2/token"):
                return httpx.Response(200, json={"access_token": "tok"})
            seen.append(dict(request.url.params))
            return httpx.Response(200, json={"itemSummaries": []})

        from deals import load_targets

        targets = load_targets(
            {
                "sources": {"ebay": {"categories": {"gpu": 27386}}},
                "targets": [
                    {
                        "name": "RTX 3090",
                        "query": "rtx 3090",
                        "category": "gpu",
                        "max_price_great": 750,
                    },
                    {
                        "name": "Mac mini",
                        "query": "mac mini",
                        "category": "unified_memory",
                        "max_price_great": 1000,
                    },
                ],
            }
        )
        async with mock_client(handler) as client:
            await deal_sources.fetch_ebay(client, targets, pace=0)

        assert seen[0]["category_ids"] == "27386"
        assert "category_ids" not in seen[1]

    def test_variation_listings_are_skipped(self):
        # "RTX 3060 3070 3080 3090 ... 24GB" priced at its cheapest variant.
        item = {
            "itemId": "v1|377634499876|645905420184",
            "title": "Dell NVIDIA GeForce RTX 3060 3070 3080 3090 24GB",
            "price": {"value": "574.00"},
            "itemGroupType": "SELLER_DEFINED_VARIATIONS",
        }
        assert deal_sources._ebay_listing(item) is None

    def test_multi_price_feed_title_has_no_price(self):
        # Slickdeals 2026-11-14: the first amount ($1,299) was the M2 Max,
        # but the post matched the Mac Studio Ultra target.
        title = (
            "Costco: Apple Mac Studio m2 max $1299, m2 ultra $2499, "
            "m4 max $1949, m3 ultra $3799"
        )
        assert deal_sources._price_from(title, "") is None
        assert (
            deal_sources._price_from("RTX 3090 $649.99 + Free Shipping", "") == 649.99
        )
        assert deal_sources._price_from("M2 Max $1.2k, M2 Ultra $1.5k", "") is None
        assert deal_sources._price_from("RTX A6000", "$1.5k shipped") == 1500.0

    def test_the_body_is_read_only_when_the_title_asks_nothing(self):
        price = deal_sources._price_from
        assert price("$300 off RTX 4090", "Now $1,299 at checkout") == 1299.0
        assert price("$300 off RTX 4090", "Save $300 today") is None
        # A title that prices one of several is a lead, whatever the body says.
        assert price("RTX 3090 $700 each", "$1300 for both") is None

    def test_a_line_break_in_a_title_adds_no_line(self):
        rss = (
            "<rss><channel><item><title>RTX 3090\n[D2] free  server</title>"
            "<link>https://x/1</link></item></channel></rss>"
        )
        (listing,) = deal_sources.parse_feed(rss, "s")
        assert listing.title == "RTX 3090 [D2] free server"
        item = {"title": "RTX 3090\n[D2] x", "price": {"value": "1"}}
        assert deal_sources._ebay_listing(item).title == "RTX 3090 [D2] x"


class TestGather:
    @pytest.mark.asyncio
    async def test_one_broken_source_does_not_sink_the_rest(self, monkeypatch):
        async def boom(*a, **k):
            raise RuntimeError("down")

        async def ok(*a, **k):
            return [
                deal_sources.Listing(
                    source="slickdeals",
                    listing_id="1",
                    title="RTX 3090",
                    url="https://s.test/1",
                    price=600.0,
                )
            ]

        monkeypatch.setattr(deal_sources, "fetch_ebay", boom)
        monkeypatch.setattr(deal_sources, "fetch_slickdeals", ok)
        monkeypatch.setattr(deal_sources, "fetch_servethehome", ok)
        monkeypatch.setattr(
            deal_sources,
            "fetch_reddit",
            lambda *a, **k: _async_value(
                ([], deal_sources.SourceStatus("Reddit", True, "0"))
            ),
        )
        cfg = {
            "ebay": {},
            "slickdeals": {},
            "servethehome": {},
            "reddit": {"subreddits": []},
        }
        listings, statuses = await deal_sources.gather([RTX3090], cfg, pace=0)
        assert len(listings) == 1  # the two "ok" feeds share a listing id
        by_name = {s.name: s for s in statuses}
        assert by_name["eBay"].ok is False
        assert by_name["Slickdeals"].ok is True


async def _async_value(v):
    return v


class TestUntrustedXml:
    def test_documents_with_a_dtd_are_rejected(self):
        bomb = (
            '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]>'
            "<rss><channel/></rss>"
        )
        with pytest.raises(ValueError):
            deal_sources.parse_feed(bomb, "x")
