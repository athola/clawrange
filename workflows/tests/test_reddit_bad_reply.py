"""A 200 from search.json that is not a listing: one failed request, never a
crash that loses what other subreddits gave."""

from datetime import UTC, datetime

import httpx
import pytest

import reddit_search
from errors import UpstreamError
from reddit_search import SearchHealth
from tests.helpers import patch_reddit_transport

BAD = {
    "null": "null",
    "list": "[]",
    "text data": '{"data": "x"}',
    "text children": '{"data": {"children": "x"}}',
    "text child": '{"data": {"children": ["x"]}}',
    "text post": '{"data": {"children": [{"data": "x"}]}}',
    "page": "<html>blocked</html>",
    "empty object": "{}",
    "error object": '{"error": 403, "message": "Forbidden"}',
    "number children": '{"data": {"children": 5}}',
    "object children": '{"data": {"children": {}}}',
}


def _post(**changes) -> dict:
    return {
        "id": "g1",
        "title": "good post",
        "permalink": "/r/good/comments/g1/x/",
        "subreddit": "good",
        "created_utc": datetime.now(UTC).timestamp(),
        **changes,
    }


@pytest.fixture(params=list(BAD.values()), ids=list(BAD))
def bad_sub(request, monkeypatch):
    """r/bad and all of Reddit answer with the bad body, r/good with a post."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/r/good/"):
            return httpx.Response(200, json={"data": {"children": [{"data": _post()}]}})
        return httpx.Response(200, text=request.param)

    patch_reddit_transport(monkeypatch, handler)


@pytest.mark.asyncio
async def test_other_subreddits_keep_their_posts(bad_sub):
    health = SearchHealth()
    posts = await reddit_search._public_search(
        "good", ["good", "bad"], "24h", "new", 5, health
    )
    assert [p.id for p in posts] == ["g1"]
    assert (health.requests, health.ok) == (2, 1)
    assert dict(health.failures) == {"error": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes", [{"title": None}, {"score": "many"}, {"created_utc": "today"}]
)
async def test_one_odd_post_does_not_lose_the_others(monkeypatch, changes):
    children = [{"data": _post(id="odd", **changes)}, {"data": _post()}]
    patch_reddit_transport(
        monkeypatch,
        lambda req: httpx.Response(200, json={"data": {"children": children}}),
    )
    health = SearchHealth()
    posts = await reddit_search.search_subreddits("good", ["good"], health=health)
    assert [p.id for p in posts] == ["g1"]
    posts = await reddit_search.search_all("good", health=health)
    assert [p.id for p in posts] == ["g1"]
    assert (health.requests, health.ok) == (2, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("feed_mode", [False, True])
async def test_block_pages_stop_the_run_like_refusals(monkeypatch, feed_mode):
    monkeypatch.setattr(reddit_search, "FEED_PACE_S", 0)
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(200, text="<html>blocked</html>")

    patch_reddit_transport(monkeypatch, handler)
    health = SearchHealth(feed_mode=feed_mode)
    subs = [f"s{i}" for i in range(10)]
    with pytest.raises(UpstreamError):
        await reddit_search.search_subreddits(
            "x", subs, health=health, feed_fallback=True
        )
    assert len(calls) == health.requests == SearchHealth.BLOCK_LIMIT
    assert health.ok == 0 and health.tripped


@pytest.mark.asyncio
async def test_a_search_of_all_reddit_reports_an_outage(bad_sub):
    health = SearchHealth()
    with pytest.raises(UpstreamError):
        await reddit_search.search_all("good", health=health)
    assert (health.requests, health.ok) == (1, 0)
    assert dict(health.failures) == {"error": 1}
