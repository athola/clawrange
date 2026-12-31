"""Tests for ``GET /deals/search``."""

from types import SimpleNamespace

import pytest

import auth
import deal_search
from errors import UpstreamError


@pytest.fixture
def searched(monkeypatch):
    """What the route asked the search for."""
    calls: list = []

    async def fake(query, **options):
        calls.append((query, options))
        return {"listings": []}

    monkeypatch.setattr(deal_search, "search", fake)
    return calls


def test_the_arguments_reach_the_search(client, app, searched):
    ebay = {"marketplace": "EBAY_CA"}
    app.state.profile = SimpleNamespace(
        raw={"homelab_deals": {"sources": {"ebay": ebay}}}
    )
    reply = client.get(
        "/deals/search",
        params={
            "query": "camping tent",
            "great_price": 1299,
            "condition": "new",
            "exclude": ["footprint", "cover"],
            "sources": ["ebay"],
            "limit": 5,
        },
    )
    assert (reply.status_code, reply.json()) == (200, {"listings": []})
    assert searched == [
        (
            "camping tent",
            {
                "great_price": 1299,
                "condition": "new",
                "exclude": ["footprint", "cover"],
                "sources": ["ebay"],
                "limit": 5,
                "ebay": ebay,
            },
        )
    ]


def test_only_a_query_is_needed_and_no_profile(client, searched):
    assert client.get("/deals/search", params={"query": "lego"}).status_code == 200
    [(_, options)] = searched
    assert options["sources"] == ["ebay", "slickdeals"]
    assert (options["great_price"], options["ebay"]) == (None, {})


@pytest.mark.parametrize(
    "bad",
    [
        {"query": "x"},
        {"query": "!!!"},
        {"query": "x" * 101},
        {"query": "lego", "great_price": 0},
        {"query": "lego", "great_price": "nan"},
        {"query": "lego", "condition": "broken"},
        {"query": "lego", "sources": ["reddit"]},
        {"query": "lego", "limit": 26},
    ],
)
def test_a_bad_argument_is_refused_before_any_search(client, searched, bad):
    assert client.get("/deals/search", params=bad).status_code == 422
    assert searched == []


def test_no_source_answering_is_502_with_the_reason(client, monkeypatch):
    async def fail(query, **options):
        raise UpstreamError("eBay: down; Slickdeals: down")

    monkeypatch.setattr(deal_search, "search", fail)
    reply = client.get("/deals/search", params={"query": "lego"})
    assert reply.status_code == 502
    assert reply.json()["detail"] == (
        "deal search failed: eBay: down; Slickdeals: down"
    )


def test_a_caller_without_the_token_is_refused(client, app, searched):
    app.dependency_overrides.pop(auth.require_token)
    assert client.get("/deals/search", params={"query": "lego"}).status_code == 401
    assert searched == []
