"""Reddit through web search, for the hot pulse while Reddit is retired (TR-029)."""

from unittest.mock import AsyncMock, patch

import httpx
import pytest

import generators
import llm_proxy
import reddit_web
from errors import UpstreamError

FAKE_KEY = {"OPENROUTER_API_KEY": "test-key"}

# A real recent post id; the tests derive older ids from it.
NEW_ID = "1yfpyit"


def _b36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = digits[r] + out
    return out


def _days_before(post_id: str, days: float) -> str:
    return _b36(int(post_id, 36) - int(days * reddit_web.IDS_PER_DAY))


def _cite(post_id: str, title: str = "t", content: str = "", sub: str = "ClaudeAI"):
    return {
        "url": f"https://www.reddit.com/r/{sub}/comments/{post_id}/slug/?sort=new",
        "title": f"{title} : r/{sub}",
        "content": content,
    }


# ─── Pure core ─────────────────────────────────────────────────────


class TestPostFromCitation:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.reddit.com/r/ClaudeAI/comments/1y3n4qg/how_are_you?sort=new",
            "https://reddit.com/r/ClaudeAI/comments/1y3n4qg",
            "https://old.reddit.com/r/ClaudeAI/comments/1y3n4qg/x/?cb=20261124",
            "https://www.reddit.com/r/ClaudeAI/comments/1Y3N4QG/",
        ],
    )
    def test_url_is_rebuilt_from_subreddit_and_id(self, url):
        post = reddit_web.post_from_citation({"url": url, "title": "T"})
        assert post is not None
        assert post.id == "1y3n4qg"
        assert post.url == "https://www.reddit.com/r/ClaudeAI/comments/1y3n4qg/"
        assert post.subreddit == "ClaudeAI"

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.reddit.com/r/ClaudeAI/",
            "https://www.reddit.com/user/someone/",
            "https://example.com/r/ClaudeAI/comments/1y3n4qg/",
            "https://notreddit.com/r/ClaudeAI/comments/1y3n4qg/",
            "",
        ],
    )
    def test_other_pages_are_not_threads(self, url):
        assert reddit_web.post_from_citation({"url": url}) is None

    def test_title_drops_the_subreddit_suffix_and_engagement_is_unknown(self):
        post = reddit_web.post_from_citation(_cite("1abcdef", "Skills vs. MCP"))
        assert post.title == "Skills vs. MCP"
        assert post.engagement_known is False

    def test_snippet_is_the_cited_text_capped(self):
        text = "x" * (reddit_web.SNIPPET_CHARS + 50)
        post = reddit_web.post_from_citation(_cite("1abcdef", content=text))
        assert post.snippet == "x" * reddit_web.SNIPPET_CHARS

    def test_one_post_per_id(self):
        posts = reddit_web.posts_from_citations(
            [_cite("1abcdef", "first"), _cite("1abcdef", "second"), _cite("1abcdeg")]
        )
        got = [(p.id, p.title) for p in posts]
        assert got == [("1abcdef", "first"), ("1abcdeg", "t")]


class TestFreshness:
    def test_newest_compares_ids_as_numbers(self):
        # "zzzzzz" sorts after "1000000" as text but is the smaller id.
        low, high = "zzzzzz", _b36(int("zzzzzz", 36) + 1000)
        assert len(low) < len(high)
        posts = reddit_web.posts_from_citations([_cite(low), _cite(high)])
        assert reddit_web.newest(None, posts) == high

    def test_one_far_ahead_id_cannot_move_the_mark(self):
        # A single bad id would make every real thread look old.
        bogus = _b36(int(NEW_ID, 36) + 400 * reddit_web.IDS_PER_DAY)
        posts = reddit_web.posts_from_citations([_cite(bogus), _cite(NEW_ID)])
        assert reddit_web.newest(NEW_ID, posts) == NEW_ID
        assert reddit_web.newest(None, posts) is None

    def test_a_new_high_backed_by_a_second_thread_moves_the_mark(self):
        ahead = _b36(int(NEW_ID, 36) + 3 * reddit_web.IDS_PER_DAY)
        near = _days_before(ahead, 1)
        posts = reddit_web.posts_from_citations([_cite(ahead), _cite(near)])
        assert reddit_web.newest(NEW_ID, posts) == ahead

    def test_overlong_ids_are_not_threads(self):
        url = "https://www.reddit.com/r/x/comments/zzzzzzzzzzzz/"
        assert reddit_web.post_from_citation({"url": url}) is None

    def test_newest_keeps_a_higher_stored_mark(self):
        posts = reddit_web.posts_from_citations(
            [_cite(_days_before(NEW_ID, 3)), _cite(_days_before(NEW_ID, 4))]
        )
        assert reddit_web.newest(NEW_ID, posts) == NEW_ID
        assert reddit_web.newest(None, []) is None

    def test_window_keeps_recent_and_drops_old(self):
        recent, old = _days_before(NEW_ID, 5), _days_before(NEW_ID, 20)
        posts = reddit_web.posts_from_citations([_cite(recent), _cite(old)])
        kept = reddit_web.fresh(posts, NEW_ID, 14)
        assert [p.id for p in kept] == [recent]

    def test_window_is_capped_at_the_scan_cache_age(self):
        old = _days_before(NEW_ID, 30)
        posts = reddit_web.posts_from_citations([_cite(old)])
        assert reddit_web.fresh(posts, NEW_ID, 90) == []

    def test_site_filters(self):
        assert reddit_web.site_filters(["b", "A", "b", " "]) == [
            "reddit.com/r/A",
            "reddit.com/r/b",
        ]
        assert reddit_web.site_filters([]) == ["reddit.com"]


# ─── Shell ─────────────────────────────────────────────────────────


class TestSearch:
    @pytest.mark.asyncio
    async def test_passes_query_and_filters_and_parses(self, monkeypatch):
        calls = []

        async def fake(query, domains, max_results):
            calls.append((query, domains, max_results))
            return [_cite("1abcdef"), {"url": "https://example.com/x"}]

        monkeypatch.setattr(llm_proxy, "search_citations", fake)
        result = await reddit_web.search("skills sync", ["ClaudeAI"], 5)
        assert calls == [("Reddit threads: skills sync", ["reddit.com/r/ClaudeAI"], 5)]
        assert [p.id for p in result.posts] == ["1abcdef"]
        assert result.cited == 2

    @pytest.mark.asyncio
    async def test_a_failed_tier_is_an_upstream_error_with_its_cause(self, monkeypatch):
        monkeypatch.setattr(llm_proxy, "search_citations", AsyncMock(return_value=None))
        monkeypatch.setattr(
            llm_proxy, "describe_last_failure", lambda: "search: HTTP 502"
        )
        with pytest.raises(UpstreamError, match="HTTP 502"):
            await reddit_web.search("q", ["ClaudeAI"])

    @pytest.mark.asyncio
    async def test_no_cited_page_is_an_upstream_error(self, monkeypatch):
        monkeypatch.setattr(llm_proxy, "search_citations", AsyncMock(return_value=[]))
        with pytest.raises(UpstreamError, match="cited no pages"):
            await reddit_web.search("q", ["ClaudeAI"])

    def test_configured_needs_the_search_key(self, monkeypatch):
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        assert reddit_web.configured() is False
        monkeypatch.setenv("OPENROUTER_API_KEY", "k")
        assert reddit_web.configured() is True


def _reply(content: str, citations: list[dict]) -> httpx.Response:
    annotations = [{"type": "url_citation", "url_citation": c} for c in citations]
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": content,
                        "annotations": annotations,
                    }
                }
            ]
        },
    )


@patch.dict("os.environ", FAKE_KEY)
@patch("llm_proxy._circuit_open", return_value=False)
@patch("llm_proxy._check_openrouter_balance", AsyncMock(return_value=50.0))
class TestSearchCitations:
    @pytest.mark.asyncio
    async def test_sends_the_site_search_plugin_and_returns_citations(self, _cb):
        call = AsyncMock(return_value=_reply("OK", [_cite("1abcdef")]))
        with patch("llm_proxy._call_provider", call):
            found = await llm_proxy.search_citations("q", ["reddit.com/r/A"], 7)
        assert found == [_cite("1abcdef")]
        body = call.call_args[0][2]
        assert body["plugins"] == [
            {
                "id": "web",
                "engine": "parallel",
                "max_results": 7,
                "include_domains": ["reddit.com/r/A"],
            }
        ]

    @pytest.mark.asyncio
    async def test_empty_reply_text_with_citations_is_a_success(self, _cb):
        call = AsyncMock(return_value=_reply("", [_cite("1abcdef")]))
        with (
            patch("llm_proxy._call_provider", call),
            patch("llm_proxy._record_failure") as failed,
        ):
            found = await llm_proxy.search_citations("q", ["reddit.com"])
        assert found == [_cite("1abcdef")]
        failed.assert_not_called()

    @pytest.mark.asyncio
    async def test_http_error_is_none_with_a_cause(self, _cb):
        call = AsyncMock(return_value=httpx.Response(502, text="bad gateway"))
        with patch("llm_proxy._call_provider", call):
            assert await llm_proxy.search_citations("q", ["reddit.com"]) is None
        assert "search" in llm_proxy.describe_last_failure()

    @pytest.mark.asyncio
    async def test_balance_floor_holds_without_a_call(self, _cb):
        call = AsyncMock()
        with (
            patch("llm_proxy._call_provider", call),
            patch("llm_proxy.search_allowed", AsyncMock(return_value=False)),
        ):
            assert await llm_proxy.search_citations("q", ["reddit.com"]) is None
        call.assert_not_called()
        assert "balance floor" in llm_proxy.describe_last_failure()


# ─── Hot pulse ─────────────────────────────────────────────────────


@pytest.fixture
def web_pulse(monkeypatch, brain_db):
    """A retired Reddit, a configured search tier and a stubbed Telegram."""
    monkeypatch.delenv("REDDIT_PUBLIC_FALLBACK", raising=False)
    for name in (
        "REDDIT_CLIENT_ID",
        "REDDIT_CLIENT_SECRET",
        "REDDIT_USERNAME",
        "REDDIT_PASSWORD",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(generators, "_is_quiet_hours", lambda *a, **kw: False)
    monkeypatch.setattr(generators, "_HOT_PULSE_IN_QUIET_HOURS", False)
    monkeypatch.setattr(generators, "_LAST_HOT_PULSE_DELIVERY_AT", None)
    brain_db.upsert_project(
        "skrills",
        "athola",
        "skrills",
        topics=["agent-skills"],
        subreddits=["ClaudeAI"],
        search_terms=["skills sync"],
    )
    brain_db.upsert_schedule("hot_pulse", "hp", "hot_pulse", "0 */2 * * *")
    sent: list[str] = []

    async def notify(text):
        sent.append(text)
        return True

    monkeypatch.setattr("telegram.notify", notify)
    return sent


def _status(brain_db) -> str:
    return brain_db.get_schedule("hot_pulse")["last_status"]


class TestWebPulse:
    @pytest.mark.asyncio
    async def test_delivers_fresh_relevant_threads_once(
        self, web_pulse, brain_db, monkeypatch
    ):
        recent, old = _days_before(NEW_ID, 2), _days_before(NEW_ID, 40)
        citations = [
            _cite(NEW_ID, "How do you keep skills sync across agents?"),
            # The title has no keyword; the cited page text does.
            _cite(
                recent, "Symlinks everywhere?", content="I want skills sync for Codex"
            ),
            _cite(old, "Old skills sync thread"),
            _cite(_days_before(NEW_ID, 1), "Unrelated question"),
        ]
        monkeypatch.setattr(
            llm_proxy, "search_citations", AsyncMock(return_value=citations)
        )

        await generators.hot_pulse_generator(brain_db)

        msg = "\n".join(web_pulse)
        assert f"/comments/{NEW_ID}/" in msg and f"/comments/{recent}/" in msg
        assert f"/comments/{old}/" not in msg
        assert "Unrelated question" not in msg
        assert "via web search" in msg
        assert _status(brain_db).startswith("ok (2 picks; web search: 4 pages")
        assert brain_db.get_mark(reddit_web.NEWEST_MARK) == NEW_ID

        web_pulse.clear()
        monkeypatch.setattr(generators, "_LAST_HOT_PULSE_DELIVERY_AT", None)
        await generators.hot_pulse_generator(brain_db)
        assert web_pulse == []
        assert _status(brain_db).startswith("ok (0 picks")

    @pytest.mark.asyncio
    async def test_window_counts_from_the_stored_mark(
        self, web_pulse, brain_db, monkeypatch
    ):
        # A run that only finds older threads still measures from the
        # newest id an earlier run saw.
        brain_db.set_mark(reddit_web.NEWEST_MARK, NEW_ID)
        stale = _days_before(NEW_ID, 20)
        monkeypatch.setattr(
            llm_proxy,
            "search_citations",
            AsyncMock(return_value=[_cite(stale, "skills sync again")]),
        )
        await generators.hot_pulse_generator(brain_db)
        assert web_pulse == []
        assert brain_db.get_mark(reddit_web.NEWEST_MARK) == NEW_ID
        assert "0 fresh" in _status(brain_db)

    @pytest.mark.asyncio
    async def test_failed_search_is_an_outage_not_a_quiet_run(
        self, web_pulse, brain_db, monkeypatch
    ):
        monkeypatch.setattr(llm_proxy, "search_citations", AsyncMock(return_value=[]))
        await generators.hot_pulse_generator(brain_db)
        assert web_pulse == []
        assert _status(brain_db).startswith("web search outage, 0 picks")
        assert "cited no pages" in _status(brain_db)

    @pytest.mark.asyncio
    async def test_one_failed_project_is_not_an_outage(
        self, web_pulse, brain_db, monkeypatch
    ):
        brain_db.upsert_project("other", "o", "r", topics=["x"], subreddits=["a"])
        brain_db.set_mark(reddit_web.NEWEST_MARK, NEW_ID)

        async def fake(query, *a, **kw):
            # skrills' search works; the other project's fails.
            return [_cite(NEW_ID, "skills sync")] if "skills sync" in query else None

        monkeypatch.setattr(llm_proxy, "search_citations", fake)
        await generators.hot_pulse_generator(brain_db)
        status = _status(brain_db)
        assert status.startswith("ok (1 picks")
        assert "1/2 searches failed" in status

    @pytest.mark.asyncio
    async def test_an_unexpected_error_still_writes_the_status(
        self, web_pulse, brain_db, monkeypatch
    ):
        monkeypatch.setattr(
            llm_proxy, "search_citations", AsyncMock(side_effect=KeyError("plugins"))
        )
        await generators.hot_pulse_generator(brain_db)
        assert _status(brain_db).startswith("web search outage, 0 picks")

    @pytest.mark.asyncio
    async def test_no_search_key_keeps_the_retired_status(
        self, web_pulse, brain_db, monkeypatch
    ):
        monkeypatch.delenv("OPENROUTER_API_KEY")
        search = AsyncMock()
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        await generators.hot_pulse_generator(brain_db)
        search.assert_not_called()
        assert (
            _status(brain_db)
            == "ok (0 picks; reddit retired; web search not configured)"
        )
