"""Tests for reddit_search source-health reporting on the public fallback."""

import httpx
import pytest

import reddit_search
from errors import UpstreamError
from reddit_search import SearchHealth
from tests.helpers import patch_reddit_transport


class TestSearchHealth:
    """GIVEN Reddit blocks the unauthenticated endpoint
    WHEN the digest searches several subreddits
    THEN the failures are counted and the run stops hammering Reddit."""

    @pytest.mark.asyncio
    async def test_counts_blocked_responses_and_trips(self, monkeypatch):
        calls: list[str] = []

        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(403)

        patch_reddit_transport(monkeypatch, handler)
        health = SearchHealth()
        subs = [f"sub{i}" for i in range(10)]
        # No subreddit could be read: an outage, not an empty result (#26).
        with pytest.raises(UpstreamError):
            await reddit_search.search_subreddits(
                "claude", subs, since="24h", health=health
            )

        assert health.mode == "public"
        assert health.failures == {"403": SearchHealth.BLOCK_LIMIT}
        assert health.tripped
        assert health.skipped == 10 - SearchHealth.BLOCK_LIMIT
        assert len(calls) == SearchHealth.BLOCK_LIMIT

    @pytest.mark.asyncio
    async def test_feed_fallback_trips_on_refused_feeds_too(self, monkeypatch):
        calls: list[str] = []

        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(403)

        patch_reddit_transport(monkeypatch, handler)

        async def no_sleep(_s):
            return None

        monkeypatch.setattr(reddit_search, "_sleep", no_sleep)
        health = SearchHealth()
        subs = [f"sub{i}" for i in range(10)]
        with pytest.raises(UpstreamError):
            await reddit_search.search_subreddits(
                "claude", subs, since="24h", health=health, feed_fallback=True
            )

        # One refused JSON search switches the run to feeds; BLOCK_LIMIT
        # refused feeds then trip it, and the remaining subs are skipped.
        assert health.mode == "rss"
        assert health.failures == {"403": 1 + SearchHealth.BLOCK_LIMIT}
        assert health.tripped
        assert health.skipped == 10 - SearchHealth.BLOCK_LIMIT
        assert len(calls) == 1 + SearchHealth.BLOCK_LIMIT

    @pytest.mark.asyncio
    async def test_success_resets_block_streak(self, monkeypatch):
        statuses = iter([429, 200, 429, 200])

        def handler(request):
            return httpx.Response(next(statuses), json={"data": {"children": []}})

        patch_reddit_transport(monkeypatch, handler)
        health = SearchHealth()
        await reddit_search.search_subreddits(
            "claude", ["a", "b", "c", "d"], since="24h", health=health
        )
        assert health.ok == 2
        assert health.failures == {"429": 2}
        assert not health.tripped

    @pytest.mark.asyncio
    async def test_search_all_skips_when_tripped(self, monkeypatch):
        def handler(request):  # pragma: no cover - must not be called
            raise AssertionError("tripped health must skip the request")

        patch_reddit_transport(monkeypatch, handler)
        health = SearchHealth()
        for _ in range(SearchHealth.BLOCK_LIMIT):
            health.record(403)
        with pytest.raises(UpstreamError):
            await reddit_search.search_all("claude", health=health)
        assert health.skipped == 1

    def test_summary_names_the_fix_when_blocked(self):
        health = SearchHealth(mode="public")
        for _ in range(3):
            health.record(403)
        assert "403" in health.summary()
        assert "0/3" in health.summary()
