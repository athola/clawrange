"""Research's discourse channel reads Reddit through web search while
Reddit is retired (TR-029)."""

from unittest.mock import AsyncMock

import pytest

import llm_proxy
import reddit_search
import reddit_web
import research
from errors import UpstreamError

CREDS = (
    "REDDIT_CLIENT_ID",
    "REDDIT_CLIENT_SECRET",
    "REDDIT_USERNAME",
    "REDDIT_PASSWORD",
)


def _cite(post_id, title="t", content="", sub="mcp"):
    return {
        "url": f"https://www.reddit.com/r/{sub}/comments/{post_id}/slug/",
        "title": f"{title} : r/{sub}",
        "content": content,
    }


@pytest.fixture
def via_web(monkeypatch, brain_db):
    """A retired Reddit with a configured search tier."""
    monkeypatch.delenv("REDDIT_PUBLIC_FALLBACK", raising=False)
    for name in CREDS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    assert reddit_search.retired() and reddit_web.configured()


class TestFetch:
    @pytest.mark.asyncio
    async def test_threads_become_findings_with_their_urls(self, via_web, monkeypatch):
        search = AsyncMock(
            return_value=[
                _cite("1abcdef", "FastMCP auth?", content="x" * 900),
                {"url": "https://example.com/not-a-thread"},
            ]
        )
        monkeypatch.setattr(llm_proxy, "search_citations", search)

        found = await research._fetch_reddit("fastmcp")

        assert len(found) == 1
        f = found[0]
        assert f.channel == "discourse"
        assert f.source == "reddit-web"
        assert f.url == "https://www.reddit.com/r/mcp/comments/1abcdef/"
        assert f.title == "FastMCP auth?"
        assert f.summary == "x" * 300
        # Engagement is unknown, so no score to rank on.
        assert "score" not in f.metadata
        assert f.metadata == {"subreddit": "mcp", "engagement_known": False}

    @pytest.mark.asyncio
    async def test_searches_all_of_reddit_unless_subreddits_are_named(
        self, via_web, monkeypatch
    ):
        # The profile's own subreddits are not used: research topics reach
        # past them.
        monkeypatch.setattr(
            research.tenant_profile, "default_subreddits", lambda *a: ["ClaudeAI"]
        )
        search = AsyncMock(return_value=[_cite("1abcdef")])
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        await research._fetch_reddit("fastmcp")
        assert search.call_args[0][1] == ["reddit.com"]
        await research._fetch_reddit("fastmcp", subreddits=["mcp"])
        assert search.call_args[0][1] == ["reddit.com/r/mcp"]

    @pytest.mark.asyncio
    async def test_old_threads_are_kept(self, via_web, monkeypatch):
        # No freshness window: "abcde" is years old and still evidence.
        search = AsyncMock(return_value=[_cite("abcde"), _cite("1abcdef")])
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        found = await research._fetch_reddit("t")
        assert {f.url.split("/")[-2] for f in found} == {"abcde", "1abcdef"}

    @pytest.mark.asyncio
    async def test_does_not_hold_the_pulse(self, via_web, monkeypatch, brain_db):
        monkeypatch.setattr(
            llm_proxy, "search_citations", AsyncMock(return_value=[_cite("1abcdef")])
        )
        await research._fetch_reddit("t")
        assert brain_db.get_mark(reddit_web.LAST_SEARCH_MARK) is None
        assert brain_db.get_mark(reddit_web.NEWEST_MARK) is None

    @pytest.mark.asyncio
    async def test_a_failed_search_is_an_upstream_error(self, via_web, monkeypatch):
        monkeypatch.setattr(llm_proxy, "search_citations", AsyncMock(return_value=None))
        with pytest.raises(UpstreamError, match="web search failed"):
            await research._fetch_reddit("t")


class TestOrchestrate:
    @pytest.mark.asyncio
    async def test_default_fan_out_includes_reddit_via_web(self, via_web, monkeypatch):
        called = []

        def fake(name):
            async def fetch(topic, **kw):
                called.append(name)
                return []

            return fetch

        monkeypatch.setattr("research._fetch_github", fake("code"))
        monkeypatch.setattr("research._fetch_web", fake("web"))
        monkeypatch.setattr("research._fetch_reddit", fake("reddit"))
        await research.orchestrate_research("t")
        assert sorted(called) == ["code", "reddit", "web"]

    @pytest.mark.asyncio
    async def test_a_failed_reddit_search_is_its_own_error(self, via_web, monkeypatch):
        # The web summary still returns while the Reddit search's failure
        # shows under discourse.
        monkeypatch.setattr(llm_proxy, "search_citations", AsyncMock(return_value=None))

        async def web(topic, **kw):
            return [
                research.Finding(
                    source="web",
                    channel="discourse",
                    title="summary",
                    url="",
                    relevance=0.4,
                    summary="s",
                )
            ]

        monkeypatch.setattr("research._fetch_web", web)
        result = await research.orchestrate_research(
            "t", channels=["discourse", "discourse_web"]
        )
        assert "web search failed" in result["errors"]["discourse"]
        assert [f["title"] for f in result["findings"]] == ["summary"]


class TestHealth:
    def test_reports_the_web_source(self, via_web):
        report = research.channel_health()["discourse"]
        assert report["configured"] is True
        assert report["source"] == "reddit-web-search"
        assert "retired" in report["reason"] and "web search" in report["reason"]
