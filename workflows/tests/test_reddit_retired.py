"""Reddit with no approved credentials is retired, not down.

conftest opts every other test into the keyless path; these drop that
flag. Retired means: no request reaches Reddit, and every caller says
"retired" instead of reporting an outage or a quiet day.
"""

from unittest.mock import AsyncMock

import httpx
import pytest

import chat_commands
import deal_sources
import generators
import reddit_search
import research
import research_router
import rundown

CREDS = (
    "REDDIT_CLIENT_ID",
    "REDDIT_CLIENT_SECRET",
    "REDDIT_USERNAME",
    "REDDIT_PASSWORD",
)


@pytest.fixture
def retired(monkeypatch):
    monkeypatch.delenv("REDDIT_PUBLIC_FALLBACK", raising=False)
    for name in CREDS:
        monkeypatch.delenv(name, raising=False)

    async def no_network(*a, **k):
        raise AssertionError("a retired Reddit made a request")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)


class TestSwitch:
    def test_no_credentials_means_retired(self, retired):
        assert reddit_search.retired()

    @pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
    def test_flag_opts_back_into_keyless(self, retired, monkeypatch, value):
        monkeypatch.setenv("REDDIT_PUBLIC_FALLBACK", value)
        assert not reddit_search.retired()

    @pytest.mark.parametrize("value", ["", "0", "false", "no"])
    def test_other_flag_values_stay_retired(self, retired, monkeypatch, value):
        monkeypatch.setenv("REDDIT_PUBLIC_FALLBACK", value)
        assert reddit_search.retired()

    def test_credentials_are_never_retired(self, retired, monkeypatch):
        for name in CREDS:
            monkeypatch.setenv(name, "x")
        assert not reddit_search.retired()

    def test_partial_credentials_stay_retired(self, retired, monkeypatch):
        monkeypatch.setenv("REDDIT_CLIENT_ID", "x")
        assert reddit_search.retired()


class TestSearch:
    @pytest.mark.asyncio
    async def test_subreddit_search_returns_nothing_without_a_request(self, retired):
        health = reddit_search.SearchHealth()
        posts = await reddit_search.search_subreddits(
            "t", ["a"], health=health, feed_fallback=True
        )
        assert posts == []
        assert health.mode == "retired"
        assert health.requests == 0

    @pytest.mark.asyncio
    async def test_all_search_returns_nothing_without_a_request(self, retired):
        health = reddit_search.SearchHealth()
        assert await reddit_search.search_all("t", health=health) == []
        assert health.mode == "retired"
        assert health.requests == 0


class TestStatus:
    def test_retired_status_is_healthy_with_no_fix(self):
        health = reddit_search.SearchHealth(mode="retired")
        status = rundown.reddit_status(health)
        assert status.ok
        assert "retired" in status.detail
        assert status.fix == ""

    def test_keyless_failure_still_reports_the_fix(self):
        health = reddit_search.SearchHealth(mode="public")
        health.record(403)
        status = rundown.reddit_status(health)
        assert not status.ok
        assert status.fix


class TestGenerators:
    @pytest.mark.asyncio
    async def test_morning_scan_queues_github_only(self, retired, brain_db):
        brain_db.upsert_project(
            "p", "o", "r", topics=["x"], subreddits=["a"], search_terms=["x"]
        )
        await generators.morning_scan_generator(brain_db)
        descs = [t["description"] for t in brain_db.list_tasks(status="pending")]
        assert len(descs) == 1
        assert descs[0].startswith("Scan github for p")

    @pytest.mark.asyncio
    async def test_hot_pulse_records_retired_not_outage(
        self, retired, monkeypatch, brain_db
    ):
        brain_db.upsert_project(
            "p", "o", "r", topics=["x"], subreddits=["a"], search_terms=["x"]
        )
        brain_db.upsert_schedule("hot_pulse", "Hot pulse", "hot_pulse", "*/5 * * * *")
        # Without a search key there is no web search to fall back on.
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        monkeypatch.setattr(generators, "_is_quiet_hours", lambda *a: False)
        notify = AsyncMock(return_value=True)
        monkeypatch.setattr("telegram.notify", notify)

        await generators.hot_pulse_generator(brain_db)

        status = brain_db.get_schedule("hot_pulse")["last_status"]
        assert status.startswith("ok")
        assert "reddit retired" in status
        notify.assert_not_awaited()


class TestCallers:
    def test_scan_route_is_503_with_the_reason(self, retired, client):
        r = client.post("/scan/reddit", json={"topic": "t", "subreddits": ["x"]})
        assert r.status_code == 503
        assert "retired" in r.json()["detail"]

    @pytest.mark.asyncio
    async def test_chat_scan_says_retired(self, retired, brain_db):
        reply = await chat_commands._handle_scan_command(
            "reddit", "t --subs a", brain_db=brain_db
        )
        assert "retired" in reply

    @pytest.mark.asyncio
    async def test_queued_scan_task_is_skipped_not_empty(self, retired, brain_db):
        brain_db.upsert_project(
            "p", "o", "r", topics=["x"], subreddits=["a"], search_terms=["x"]
        )
        reply = await research_router._try_marketing_scan(
            "Scan reddit for p: search 'x' across a.", brain_db
        )
        assert reply is not None
        assert "skipped" in reply
        assert "no new relevant posts" not in reply

    @pytest.mark.asyncio
    async def test_deals_skip_reddit(self, retired):
        async with httpx.AsyncClient() as http:
            listings, status = await deal_sources.fetch_reddit(http, ["hardwareswap"])
        assert listings == []
        assert status.ok
        assert "retired" in status.detail


class TestResearch:
    def test_health_names_the_retirement(self, retired, monkeypatch):
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        report = research.channel_health()["discourse"]
        assert report["configured"] is False
        assert "retired" in report["reason"]

    @pytest.mark.asyncio
    async def test_default_fan_out_leaves_reddit_out(self, retired, monkeypatch):
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        called = []

        async def fake(name):
            async def fetch(topic, **kw):
                called.append(name)
                return []

            return fetch

        monkeypatch.setattr("research._fetch_github", await fake("code"))
        monkeypatch.setattr("research._fetch_web", await fake("web"))
        monkeypatch.setattr("research._fetch_reddit", await fake("reddit"))

        result = await research.orchestrate_research("t")

        assert sorted(called) == ["code", "web"]
        assert not result.get("errors")

    @pytest.mark.asyncio
    async def test_asking_for_reddit_reports_why(self, retired, monkeypatch):
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        with pytest.raises(reddit_search.RedditRetired, match="retired"):
            await research._fetch_reddit("t")
