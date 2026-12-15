"""Research's discourse channel reads Reddit through web search while
Reddit is retired (TR-029)."""

from datetime import timedelta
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


NOW = reddit_web.SEED_MARK.at + timedelta(days=20)
MARK = reddit_web.Mark(reddit_web.SEED_MARK.id, NOW).dump()


def _days_before(post_id: str, days: float) -> str:
    """An id `days` of posting below `post_id`, as base 36."""
    value = reddit_web.id_value(post_id) - int(days * reddit_web.IDS_PER_DAY)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while value:
        value, r = divmod(value, 36)
        out = digits[r] + out
    return out


NEW = reddit_web.SEED_MARK.id
DAYS_3 = _days_before(NEW, 3)
OLD_2Y = _days_before(NEW, 730)


@pytest.fixture
def clock(monkeypatch):
    """Today is NOW, and the stored mark (MARK) says SEED_MARK's id was
    the newest post at NOW."""
    monkeypatch.setattr(reddit_web, "utcnow", lambda: NOW)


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
    async def test_threads_become_findings_with_their_urls(
        self, via_web, monkeypatch, clock
    ):
        search = AsyncMock(
            return_value=[
                _cite(NEW, "FastMCP auth?", content="x" * 900),
                {"url": "https://example.com/not-a-thread"},
            ]
        )
        monkeypatch.setattr(llm_proxy, "search_citations", search)

        found = await research._fetch_reddit("fastmcp")

        assert len(found) == 1
        f = found[0]
        assert f.channel == "discourse"
        assert f.source == "reddit-web"
        assert f.url == f"https://www.reddit.com/r/mcp/comments/{NEW}/"
        assert f.title == "FastMCP auth?"
        assert f.summary == "x" * 300
        # Engagement is unknown, so no score to rank on.
        assert "score" not in f.metadata
        assert f.metadata["subreddit"] == "mcp"
        assert f.metadata["engagement_known"] is False

    @pytest.mark.asyncio
    async def test_searches_all_of_reddit_unless_subreddits_are_named(
        self, via_web, monkeypatch
    ):
        # The profile's own subreddits are not used: research topics reach
        # past them.
        monkeypatch.setattr(
            research.tenant_profile, "default_subreddits", lambda *a: ["ClaudeAI"]
        )
        search = AsyncMock(return_value=[_cite(NEW)])
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        await research._fetch_reddit("fastmcp")
        assert search.call_args[0][1] == ["reddit.com"]
        await research._fetch_reddit("fastmcp", subreddits=["mcp"])
        assert search.call_args[0][1] == ["reddit.com/r/mcp"]

    @pytest.mark.asyncio
    async def test_old_threads_are_kept_whatever_since_says(
        self, via_web, monkeypatch, clock
    ):
        """The search ranks by relevance and cites mostly old threads (2 of
        29 under 30 days when probed), so a 30-day window would empty the
        channel. `since` drops nothing here: each thread is kept and
        labelled with its age, and ranking prefers the young."""
        search = AsyncMock(
            return_value=[_cite(NEW), _cite(DAYS_3), _cite(OLD_2Y), _cite("abcde")]
        )
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        found = await research._fetch_reddit("t", since="24h", reddit_mark=MARK)
        assert [f.url.split("/")[-2] for f in found] == [NEW, DAYS_3, OLD_2Y, "abcde"]

    @pytest.mark.asyncio
    async def test_an_id_above_the_ceiling_is_dropped(
        self, via_web, monkeypatch, clock
    ):
        search = AsyncMock(return_value=[_cite(NEW), _cite("zzzzzzz")])
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        found = await research._fetch_reddit("t", reddit_mark=MARK)
        assert [f.url.split("/")[-2] for f in found] == [NEW]

    @pytest.mark.asyncio
    async def test_findings_carry_an_estimated_age(self, via_web, monkeypatch, clock):
        """The age ranks a fresh thread above an old one (the recency bonus
        reads `year`), and tells the reader how old the evidence is."""
        search = AsyncMock(return_value=[_cite(OLD_2Y), _cite(DAYS_3)])
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        found = await research._fetch_reddit("t", reddit_mark=MARK)
        by_id = {f.url.split("/")[-2]: f for f in found}
        assert by_id[DAYS_3].metadata["age_days_estimated"] == pytest.approx(3, abs=0.2)
        assert by_id[OLD_2Y].metadata["age_days_estimated"] > 700
        assert by_id[DAYS_3].metadata["year"] == (NOW - timedelta(days=3)).year
        ranked = research.rank_findings(found)
        assert ranked[0].url.split("/")[-2] == DAYS_3

    @pytest.mark.asyncio
    async def test_without_a_stored_mark_the_seed_is_used(
        self, via_web, monkeypatch, clock
    ):
        """No stored mark (the heartbeat's research tasks): ages count from
        the seed, whose id the clock has moved on from by 20 days, read
        slow (ESTIMATE_LEAN)."""
        search = AsyncMock(return_value=[_cite(reddit_web.SEED_MARK.id)])
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        [seeded] = await research._fetch_reddit("t")
        assert seeded.metadata["age_days_estimated"] == pytest.approx(
            20 * reddit_web.ESTIMATE_LEAN, abs=0.2
        )
        [marked] = await research._fetch_reddit("t", reddit_mark=MARK)
        assert marked.metadata["age_days_estimated"] == 0

    @pytest.mark.asyncio
    async def test_limit_is_held_to_what_the_search_returns(self, via_web, monkeypatch):
        search = AsyncMock(return_value=[_cite(NEW)])
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        await research._fetch_reddit("t", limit=50)
        assert search.call_args[0][2] == llm_proxy.MAX_SITE_RESULTS

    @pytest.mark.asyncio
    async def test_research_has_its_own_breaker(self, via_web, monkeypatch):
        """Research searches run on demand with no interval guard; their
        failures must not open the breaker the hot pulse reads."""
        search = AsyncMock(return_value=None)
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        monkeypatch.setattr(
            llm_proxy,
            "tier_failure",
            lambda tier: (
                "research breaker open"
                if tier == llm_proxy.RESEARCH_SEARCH_TIER
                else None
            ),
        )
        with pytest.raises(UpstreamError, match="research breaker open"):
            await research._fetch_reddit("t")
        assert search.call_args.kwargs["tier_name"] == llm_proxy.RESEARCH_SEARCH_TIER

    @pytest.mark.asyncio
    async def test_does_not_hold_the_pulse(self, via_web, monkeypatch, brain_db):
        monkeypatch.setattr(
            llm_proxy, "search_citations", AsyncMock(return_value=[_cite(NEW)])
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


class TestBreakerKey:
    @pytest.mark.asyncio
    async def test_search_citations_runs_on_the_tier_it_is_given(self, monkeypatch):
        seen = []

        async def budget(tier_name="search"):
            seen.append(("budget", tier_name))
            return 1.0

        async def attempt(tier_name, *a, annotations_out=None, **kw):
            seen.append(("attempt", tier_name))
            annotations_out.append({"url": "https://www.reddit.com/r/a/comments/x1/"})
            return "OK"

        monkeypatch.setattr(llm_proxy, "_search_budget", budget)
        monkeypatch.setattr(llm_proxy, "_background_attempt", attempt)
        monkeypatch.setitem(
            llm_proxy.CONFIG, "search", {"provider": "openrouter", "models": ["m"]}
        )
        await llm_proxy.search_citations(
            "q", ["reddit.com"], tier_name=llm_proxy.RESEARCH_SEARCH_TIER
        )
        await llm_proxy.search_citations("q", ["reddit.com"])
        assert seen == [
            ("budget", llm_proxy.RESEARCH_SEARCH_TIER),
            ("attempt", llm_proxy.RESEARCH_SEARCH_TIER),
            ("budget", llm_proxy.SITE_SEARCH_TIER),
            ("attempt", llm_proxy.SITE_SEARCH_TIER),
        ]


class TestApi:
    def test_the_stored_mark_reaches_the_channel(self, via_web, monkeypatch, client):
        seen = {}

        async def fake(topic, channels=None, **kw):
            seen.update(kw)
            return {"findings": [], "channels": ["discourse"], "errors": {}}

        monkeypatch.setattr(research, "orchestrate_research", fake)
        client.app.state.brain_db.set_mark(reddit_web.NEWEST_MARK, MARK)
        assert client.post("/research", json={"topic": "t"}).status_code == 200
        assert seen["reddit_mark"] == MARK

    @pytest.mark.parametrize("sub", ["../x", "a b", "x" * 22, "r/mcp", "a"])
    def test_a_bad_subreddit_name_is_refused(self, via_web, client, sub):
        r = client.post("/research", json={"topic": "t", "subreddits": [sub]})
        assert r.status_code == 422

    def test_a_good_subreddit_name_is_taken(self, via_web, monkeypatch, client):
        async def fake(topic, channels=None, **kw):
            return {"findings": [], "channels": ["discourse"], "errors": {}}

        monkeypatch.setattr(research, "orchestrate_research", fake)
        r = client.post("/research", json={"topic": "t", "subreddits": ["Claude_AI"]})
        assert r.status_code == 200


class TestHealth:
    def test_reports_the_web_source(self, via_web):
        report = research.channel_health()["discourse"]
        assert report["configured"] is True
        assert report["source"] == "reddit-web-search"
        assert "retired" in report["reason"] and "web search" in report["reason"]
