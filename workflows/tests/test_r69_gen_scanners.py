"""Scanners: an upstream that could not be read never looks like "nothing"."""

import base64
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import generators
import github_search
import reddit_search
import research
from errors import UpstreamError
from reddit_search import SearchHealth

_REAL_CLIENT = httpx.AsyncClient

ARXIV = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/abs/1</id>'
    "<title>Paper</title><published>2026-01-01T00:00:00Z</published></entry></feed>"
)
S2 = {"data": [{"title": "Other", "url": "https://s2.test/1", "year": 2025}]}


def _serve(monkeypatch, handler):
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: _REAL_CLIENT(transport=httpx.MockTransport(handler), **kw),
    )


class TestAcademic:
    @pytest.mark.asyncio
    async def test_arxiv_is_asked_over_https(self, monkeypatch):
        """The http:// address answers 301, which httpx does not follow."""

        def handler(request):
            if request.url.scheme == "http":
                location = str(request.url.copy_with(scheme="https"))
                return httpx.Response(301, headers={"location": location})
            if "arxiv" in request.url.host:
                return httpx.Response(200, text=ARXIV)
            return httpx.Response(200, json=S2)

        _serve(monkeypatch, handler)
        out = await research.orchestrate_research("x", channels=["academic"])
        assert {f["source"] for f in out["findings"]} == {"arxiv", "semantic_scholar"}
        assert out["errors"] == {}

    @pytest.mark.asyncio
    async def test_one_failed_source_is_reported_and_the_other_kept(self, monkeypatch):
        def handler(request):
            if "arxiv" in request.url.host:
                return httpx.Response(200, text=ARXIV)
            return httpx.Response(429)

        _serve(monkeypatch, handler)
        out = await research.orchestrate_research("x", channels=["academic"])
        assert [f["source"] for f in out["findings"]] == ["arxiv"]
        assert out["errors"]["academic"].startswith("partial: semantic_scholar: ")

    @pytest.mark.asyncio
    async def test_both_sources_failing_is_still_an_outage(self, monkeypatch):
        _serve(monkeypatch, lambda r: httpx.Response(503))
        with pytest.raises(UpstreamError, match="every research channel failed"):
            await research.orchestrate_research("x", channels=["academic"])


EMPTY_FEED = '<feed xmlns="http://www.w3.org/2005/Atom"></feed>'
BLOCK_PAGES = [
    "<html><body>blocked<br></body>",
    "<!DOCTYPE html><html><body>blocked</body></html>",
    "<html><body>blocked</body></html>",
]


class TestRedditBlockPage:
    @staticmethod
    def _reddit(monkeypatch, page: str) -> None:
        monkeypatch.setenv("REDDIT_PUBLIC_FALLBACK", "1")
        monkeypatch.setattr(reddit_search, "has_credentials", lambda: False)
        monkeypatch.setattr(reddit_search, "_sleep", AsyncMock())

        def handler(request):
            if request.url.path.endswith("search.json"):
                return httpx.Response(403)
            return httpx.Response(200, text=page)

        _serve(monkeypatch, handler)

    @pytest.mark.parametrize("page", BLOCK_PAGES)
    @pytest.mark.asyncio
    async def test_is_a_failed_read(self, monkeypatch, page):
        self._reddit(monkeypatch, page)
        health = SearchHealth()
        with pytest.raises(UpstreamError):
            await reddit_search.search_subreddits(
                "plugin", ["a", "b"], health=health, feed_fallback=True
            )
        assert health.ok == 0
        assert health.failures["error"] == 2

    @pytest.mark.asyncio
    async def test_empty_feed_is_not_a_failure(self, monkeypatch):
        self._reddit(monkeypatch, EMPTY_FEED)
        health = SearchHealth()
        found = await reddit_search.search_subreddits(
            "plugin", ["a"], health=health, feed_fallback=True
        )
        assert found == []
        assert health.ok == 1

    @pytest.mark.asyncio
    async def test_hot_pulse_calls_it_an_outage(self, monkeypatch, brain_db):
        self._reddit(monkeypatch, BLOCK_PAGES[1])
        monkeypatch.setattr(generators, "_LAST_HOT_PULSE_DELIVERY_AT", None)
        monkeypatch.setattr(generators, "_is_quiet_hours", lambda *a: False)
        brain_db.upsert_project("p", "o", "r", topics=["plugin"], subreddits=["a"])
        brain_db.upsert_schedule("hot_pulse", "H", "hot_pulse", "0 * * * *")
        await generators.hot_pulse_generator(brain_db)
        status = brain_db.get_schedule("hot_pulse")["last_status"]
        assert status.startswith("reddit outage")

    def test_parse_refuses_a_page_that_is_not_a_feed(self):
        for page in BLOCK_PAGES:
            with pytest.raises(ValueError):
                reddit_search.parse_feed_posts(page, datetime.now(UTC))


@pytest.mark.asyncio
async def test_awesome_list_compares_whole_repo_names(monkeypatch):
    readme = (
        "- [x](https://github.com/Acme/Foo-Extra)\n"
        "- [y](https://github.com/acme/bar.git), github.com/acme/end.\n"
        "- https://github.com/acme/site.js https://github.com/acme/deep/tree/main\n"
    )
    content = base64.b64encode(readme.encode()).decode()
    repos = SimpleNamespace(
        async_get_readme=AsyncMock(
            return_value=SimpleNamespace(parsed_data=SimpleNamespace(content=content))
        )
    )
    client = SimpleNamespace(rest=SimpleNamespace(repos=repos))
    monkeypatch.setattr(github_search, "_get_client", lambda: client)
    urls = {
        "github.com/Acme/Foo": False,
        "github.com/acme/foo-extra": True,
        "github.com/Acme/Bar": True,
        "github.com/acme/end": True,
        "github.com/acme/site": False,
        "github.com/acme/deep": True,
    }
    assert await github_search.check_awesome_list("a", "b", list(urls)) == urls
