"""Reddit through web search, for the hot pulse while Reddit is retired (TR-029)."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import generators
import llm_proxy
import reddit_web
import rundown
from errors import UpstreamError
from scheduler import SCAN_CACHE_MAX_AGE_DAYS

FAKE_KEY = {"OPENROUTER_API_KEY": "test-key"}
SEED = reddit_web.SEED_MARK
RATE = reddit_web.IDS_PER_DAY


def _b36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = digits[r] + out
    return out


def _days_before(post_id: str, days: float) -> str:
    return _b36(int(post_id, 36) - int(days * RATE))


def _days_after(post_id: str, days: float) -> str:
    return _b36(int(post_id, 36) + int(days * RATE))


# The tests' clock: half a day after the seed, with NEW_ID the newest post
# then. Every other id is derived from these.
NOW = SEED.at + timedelta(hours=12)
NEW_ID = _days_after(SEED.id, 0.45)


def _posts(*ids: str):
    return reddit_web.posts_from_citations([_cite(i) for i in ids])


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


class TestMark:
    def test_round_trip(self):
        mark = reddit_web.Mark(NEW_ID, NOW)
        assert reddit_web.Mark.parse(mark.dump()) == mark

    @pytest.mark.parametrize(
        "value", [None, "", NEW_ID, f"{NEW_ID} yesterday", "!!! 2026-12-13T00:00:00"]
    )
    def test_anything_else_is_no_mark(self, value):
        assert reddit_web.Mark.parse(value) is None

    def test_a_time_without_a_zone_is_no_mark(self):
        assert reddit_web.Mark.parse(f"{NEW_ID} 2026-12-13T00:00:00") is None

    def test_no_stored_mark_or_an_older_one_is_the_seed(self):
        assert reddit_web.load_mark(None) == SEED
        older = reddit_web.Mark(_days_before(SEED.id, 1), NOW)
        assert reddit_web.load_mark(older.dump()) == SEED
        newer = reddit_web.Mark(NEW_ID, NOW)
        assert reddit_web.load_mark(newer.dump()) == newer


class TestFreshness:
    def test_ids_compare_as_numbers(self):
        # "zzzzzz" sorts after "1000000" as text but is the smaller id.
        low = "zzzzzz"
        high, near = _b36(int(low, 36) + 1000), _b36(int(low, 36) + 10)
        assert len(low) < len(high)
        mark = reddit_web.Mark(low, NOW)
        assert reddit_web.advance(mark, _posts(low, near, high), NOW).id == high

    def test_a_corroborated_new_high_moves_the_mark_and_its_time(self):
        start = reddit_web.Mark(_days_before(NEW_ID, 3), NOW - timedelta(days=3))
        posts = _posts(NEW_ID, _days_before(NEW_ID, 0.5))
        assert reddit_web.advance(start, posts, NOW) == reddit_web.Mark(NEW_ID, NOW)

    def test_an_uncorroborated_high_leaves_the_mark_as_it_was(self):
        start = reddit_web.Mark(_days_before(NEW_ID, 3), NOW - timedelta(days=3))
        posts = _posts(NEW_ID, _days_before(NEW_ID, 9))
        assert reddit_web.advance(start, posts, NOW) is start

    def test_ids_above_the_ceiling_never_move_the_mark(self):
        # Two crafted ids that back each other up are still not believed
        # when they are further ahead than the clock allows.
        mark = reddit_web.Mark(NEW_ID, NOW)
        bogus = _days_after(NEW_ID, 400)
        posts = _posts(bogus, _days_before(bogus, 0.5), NEW_ID)
        assert reddit_web.advance(mark, posts, NOW) is mark
        assert [p.id for p in reddit_web.fresh(posts, mark, NOW, 10)] == [NEW_ID]

    def test_crafted_ids_move_the_mark_at_most_the_slack_per_run(self):
        mark = reddit_web.Mark(NEW_ID, NOW)
        top = _days_after(NEW_ID, reddit_web.RISE_SLACK_DAYS - 0.1)
        moved = reddit_web.advance(mark, _posts(top, _days_before(top, 0.5)), NOW)
        assert moved.id == top
        past = _days_after(NEW_ID, reddit_web.RISE_SLACK_DAYS + 0.1)
        held = reddit_web.advance(mark, _posts(past, _days_before(past, 0.5)), NOW)
        assert held is mark

    def test_the_ceiling_grows_with_the_clock(self):
        mark = reddit_web.Mark(NEW_ID, NOW)
        later = NOW + timedelta(days=30)
        ahead = _days_after(NEW_ID, 30)
        moved = reddit_web.advance(mark, _posts(ahead, _days_before(ahead, 1)), later)
        assert moved == reddit_web.Mark(ahead, later)

    def test_a_lagging_pair_never_moves_the_estimate_back(self):
        # Search results lag: the backed-up pair is days old while today's
        # thread stands alone. Taking the pair as "newest now" would pull
        # the estimate back, drop today's thread above the ceiling and push
        # the floor onto the seen-cache prune.
        mark = reddit_web.Mark(_days_before(NEW_ID, 6), NOW - timedelta(days=6))
        old = _days_before(NEW_ID, 13)
        posts = _posts(NEW_ID, _days_before(NEW_ID, 4), _days_before(NEW_ID, 4.5), old)
        moved = reddit_web.advance(mark, posts, NOW)
        assert reddit_web.estimated_newest(moved, NOW) >= reddit_web.estimated_newest(
            mark, NOW
        )
        kept = {p.id for p in reddit_web.fresh(posts, moved, NOW, 10)}
        assert NEW_ID in kept and old not in kept

    def test_first_run_old_pair_cannot_become_the_mark(self):
        # B1: the newest thread has no neighbour within two days, but two
        # old threads sit together. They must not become the mark, and
        # neither is fresh.
        old, old_near = _days_before(NEW_ID, 700), _days_before(NEW_ID, 700.2)
        posts = _posts(NEW_ID, old, old_near)
        mark = reddit_web.advance(reddit_web.load_mark(None), posts, NOW)
        assert mark == SEED
        kept = reddit_web.fresh(posts, mark, NOW, 10)
        assert [p.id for p in kept] == [NEW_ID]

    def test_an_old_mark_still_judges_by_the_clock(self):
        # A pulse that has been off for a month: threads near the old mark
        # are a month old, even though nothing newer was found.
        mark = reddit_web.Mark(NEW_ID, NOW)
        later = NOW + timedelta(days=30)
        posts = _posts(NEW_ID, _days_before(NEW_ID, 0.5))
        assert reddit_web.fresh(posts, mark, later, 10) == []

    def test_window_keeps_recent_and_drops_old(self):
        recent, old = _days_before(NEW_ID, 5), _days_before(NEW_ID, 12)
        mark = reddit_web.Mark(NEW_ID, NOW)
        kept = reddit_web.fresh(_posts(recent, old), mark, NOW, 10)
        assert [p.id for p in kept] == [recent]

    def test_window_is_capped(self):
        mark = reddit_web.Mark(NEW_ID, NOW)
        old = _days_before(NEW_ID, reddit_web.MAX_AGE_DAYS_CAP + 1)
        assert reddit_web.fresh(_posts(old), mark, NOW, 90) == []

    def test_cap_stays_short_of_the_seen_cache_prune(self):
        # A delivered thread must leave the window days before its seen
        # row is pruned, or a rate error could deliver it twice.
        assert reddit_web.MAX_AGE_DAYS_CAP <= SCAN_CACHE_MAX_AGE_DAYS - 3

    def test_overlong_ids_are_not_threads(self):
        url = "https://www.reddit.com/r/x/comments/zzzzzzzzzzzz/"
        assert reddit_web.post_from_citation({"url": url}) is None

    def test_site_filters(self):
        assert reddit_web.site_filters(["b", "A", "b", " "]) == [
            "reddit.com/r/A",
            "reddit.com/r/b",
        ]
        assert reddit_web.site_filters([]) == ["reddit.com"]


def test_titles_lose_urls_and_line_breaks():
    title = "Look at https://example.com/x\nthis   one [now]"
    assert rundown._clean_title(title) == "Look at this one now"


class TestMarkStore:
    def test_unknown_mark_is_none(self, brain_db):
        assert brain_db.get_mark("nope") is None

    def test_a_second_set_replaces_the_first(self, brain_db):
        brain_db.set_mark("m", "a")
        brain_db.set_mark("m", "b")
        assert brain_db.get_mark("m") == "b"


# ─── Shell ─────────────────────────────────────────────────────────


class TestSearch:
    @pytest.mark.asyncio
    async def test_passes_query_and_filters_and_parses(self, monkeypatch):
        calls = []

        async def fake(query, domains, max_results, **kw):
            calls.append((query, domains, max_results))
            # The pulse keeps its own breaker (research uses another).
            assert kw["tier_name"] == llm_proxy.SITE_SEARCH_TIER
            return [_cite("1abcdef"), {"url": "https://example.com/x"}]

        monkeypatch.setattr(llm_proxy, "search_citations", fake)
        result = await reddit_web.search("skills sync", ["ClaudeAI"], 5)
        assert calls == [("Reddit threads: skills sync", ["reddit.com/r/ClaudeAI"], 5)]
        assert [p.id for p in result.posts] == ["1abcdef"]
        assert result.cited == 2

    @pytest.mark.asyncio
    async def test_a_failed_tier_is_an_upstream_error_with_its_cause(self, monkeypatch):
        monkeypatch.setattr(llm_proxy, "search_citations", AsyncMock(return_value=None))
        monkeypatch.setitem(
            llm_proxy._last_call_failures, llm_proxy.SITE_SEARCH_TIER, "HTTP 502"
        )
        # Another tier's cause is not this search's.
        monkeypatch.setitem(llm_proxy._last_call_failures, "free", "timeout")
        with pytest.raises(UpstreamError, match=r"failed \(HTTP 502\)$"):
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
    async def test_a_reply_that_cites_nothing_is_a_failure(self, _cb):
        call = AsyncMock(return_value=_reply("OK", []))
        with patch("llm_proxy._call_provider", call):
            assert await llm_proxy.search_citations("q", ["reddit.com"]) is None
        assert llm_proxy.tier_failure(llm_proxy.SITE_SEARCH_TIER) == (
            "reply cited no pages"
        )
        state = llm_proxy._circuit_state[llm_proxy.SITE_SEARCH_TIER]
        assert state["failures"] == 1

    @pytest.mark.asyncio
    async def test_http_error_trips_its_own_breaker_not_the_research_one(self, _cb):
        call = AsyncMock(return_value=httpx.Response(502, text="bad gateway"))
        with patch("llm_proxy._call_provider", call):
            assert await llm_proxy.search_citations("q", ["reddit.com"]) is None
        assert "502" in llm_proxy.tier_failure(llm_proxy.SITE_SEARCH_TIER)
        assert llm_proxy.SITE_SEARCH_TIER in llm_proxy._circuit_state
        assert llm_proxy.SEARCH_TIER not in llm_proxy._circuit_state

    @pytest.mark.asyncio
    async def test_only_cited_pages_that_are_not_persona_pages_return(self, _cb):
        thread = _cite("1abcdef")
        reply = httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "OK",
                            "annotations": [
                                {"type": "file", "file": {"url": "https://x/f"}},
                                {
                                    "type": "url_citation",
                                    "url_citation": {"title": "no url"},
                                },
                                {
                                    "type": "url_citation",
                                    "url_citation": {
                                        "url": "https://lore.example/p",
                                        "title": "lore",
                                    },
                                },
                                {"type": "url_citation", "url_citation": thread},
                            ],
                        }
                    }
                ]
            },
        )
        with (
            patch("llm_proxy._call_provider", AsyncMock(return_value=reply)),
            patch(
                "llm_proxy._is_persona_citation",
                lambda url, title: "lore.example" in url,
            ),
        ):
            found = await llm_proxy.search_citations("q", ["reddit.com"])
        assert found == [thread]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("asked", "sent"), [(500, 20), (0, 1), (7, 7)])
    async def test_max_results_is_held_to_1_to_20(self, _cb, asked, sent):
        call = AsyncMock(return_value=_reply("OK", [_cite("1abcdef")]))
        with patch("llm_proxy._call_provider", call):
            await llm_proxy.search_citations("q", ["reddit.com"], asked)
        assert call.call_args[0][2]["plugins"][0]["max_results"] == sent

    @pytest.mark.asyncio
    async def test_a_stale_cause_is_cleared_and_other_tiers_are_kept(self, _cb):
        llm_proxy._last_call_failures[llm_proxy.SITE_SEARCH_TIER] = "old cause"
        llm_proxy._last_call_failures["free"] = "chat timeout"
        call = AsyncMock(return_value=_reply("OK", [_cite("1abcdef")]))
        with patch("llm_proxy._call_provider", call):
            assert await llm_proxy.search_citations("q", ["reddit.com"])
        assert llm_proxy.tier_failure(llm_proxy.SITE_SEARCH_TIER) == ""
        with patch("llm_proxy.search_allowed", AsyncMock(return_value=False)):
            assert await llm_proxy.search_citations("q", ["reddit.com"]) is None
        cause = llm_proxy.tier_failure(llm_proxy.SITE_SEARCH_TIER)
        assert "balance floor" in cause and "old" not in cause
        assert llm_proxy._last_call_failures["free"] == "chat timeout"

    @pytest.mark.asyncio
    async def test_no_search_tier_is_named(self, _cb, monkeypatch):
        monkeypatch.setattr(llm_proxy, "CONFIG", {**llm_proxy.CONFIG, "search": None})
        assert await llm_proxy.search_citations("q", ["reddit.com"]) is None
        assert llm_proxy.tier_failure(llm_proxy.SITE_SEARCH_TIER) == (
            "no search tier configured"
        )

    @pytest.mark.asyncio
    async def test_a_spent_deadline_is_named(self, _cb, monkeypatch):
        monkeypatch.setattr(llm_proxy, "LLM_CALL_DEADLINE", 0)
        call = AsyncMock()
        with patch("llm_proxy._call_provider", call):
            assert await llm_proxy.search_citations("q", ["reddit.com"]) is None
        call.assert_not_called()
        assert "deadline reached" in llm_proxy.tier_failure(llm_proxy.SITE_SEARCH_TIER)

    @pytest.mark.asyncio
    async def test_the_research_search_sends_no_plugins(self, _cb):
        call = AsyncMock(return_value=_reply("an answer", [_cite("1abcdef")]))
        with patch("llm_proxy._call_provider", call):
            assert await llm_proxy._llm_call_search("q", 50)
        assert "plugins" not in call.call_args[0][2]

    @pytest.mark.asyncio
    async def test_balance_floor_holds_without_a_call(self, _cb):
        call = AsyncMock()
        with (
            patch("llm_proxy._call_provider", call),
            patch("llm_proxy.search_allowed", AsyncMock(return_value=False)),
        ):
            assert await llm_proxy.search_citations("q", ["reddit.com"]) is None
        call.assert_not_called()
        assert "balance floor" in llm_proxy.tier_failure(llm_proxy.SITE_SEARCH_TIER)


# ─── Hot pulse ─────────────────────────────────────────────────────


class _Clock:
    """The pulse's clock, set by the tests."""

    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(reddit_web, "utcnow", c)
    return c


@pytest.fixture
def web_pulse(monkeypatch, brain_db, clock):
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
    monkeypatch.setattr(llm_proxy, "search_allowed", AsyncMock(return_value=True))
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


def _stored_mark(brain_db):
    return reddit_web.Mark.parse(brain_db.get_mark(reddit_web.NEWEST_MARK))


def _search_returns(monkeypatch, citations):
    monkeypatch.setattr(
        llm_proxy, "search_citations", AsyncMock(return_value=citations)
    )


async def _pulse(brain_db, monkeypatch, **kw):
    monkeypatch.setattr(generators, "_LAST_HOT_PULSE_DELIVERY_AT", None)
    await generators.hot_pulse_generator(brain_db, **kw)


class TestWebPulse:
    @pytest.mark.asyncio
    async def test_delivers_fresh_relevant_threads_once(
        self, web_pulse, brain_db, monkeypatch, clock
    ):
        recent, old = _days_before(NEW_ID, 2), _days_before(NEW_ID, 40)
        _search_returns(
            monkeypatch,
            [
                _cite(NEW_ID, "How do you keep skills sync across agents?"),
                # The title has no keyword; the cited page text does.
                _cite(
                    recent,
                    "Symlinks everywhere?",
                    content="I want skills sync for Codex",
                ),
                _cite(old, "Old skills sync thread"),
                _cite(_days_before(NEW_ID, 1), "Unrelated question"),
            ],
        )

        await _pulse(brain_db, monkeypatch)

        msg = "\n".join(web_pulse)
        assert f"/comments/{NEW_ID}/" in msg and f"/comments/{recent}/" in msg
        assert f"/comments/{old}/" not in msg
        assert "Unrelated question" not in msg
        assert "10d, via web search" in msg
        assert "engagement unknown" in msg
        assert "feed fallback" not in msg and " pts" not in msg
        assert _status(brain_db).startswith("ok (2 picks; web search: 4 pages")
        assert _stored_mark(brain_db) == reddit_web.Mark(NEW_ID, NOW)

        web_pulse.clear()
        clock.advance(hours=3)
        await _pulse(brain_db, monkeypatch)
        assert web_pulse == []
        assert _status(brain_db).startswith("ok (0 picks")

    @pytest.mark.asyncio
    async def test_first_run_does_not_deliver_an_old_pair(
        self, web_pulse, brain_db, monkeypatch
    ):
        old, old_near = _days_before(NEW_ID, 700), _days_before(NEW_ID, 700.2)
        _search_returns(
            monkeypatch,
            [
                _cite(NEW_ID, "skills sync today"),
                _cite(old, "skills sync two years ago"),
                _cite(old_near, "skills sync two years ago too"),
            ],
        )
        await _pulse(brain_db, monkeypatch)
        msg = "\n".join(web_pulse)
        assert f"/comments/{NEW_ID}/" in msg
        assert old not in msg and old_near not in msg
        assert brain_db.get_mark(reddit_web.NEWEST_MARK) is None

    @pytest.mark.asyncio
    async def test_window_counts_from_the_stored_mark(
        self, web_pulse, brain_db, monkeypatch
    ):
        # Against the seed these two threads are fresh; against a stored
        # mark 15 days ahead of them they are not.
        high = reddit_web.Mark(_days_after(NEW_ID, 15), NOW)
        brain_db.set_mark(reddit_web.NEWEST_MARK, high.dump())
        _search_returns(
            monkeypatch,
            [
                _cite(NEW_ID, "skills sync again"),
                _cite(_days_before(NEW_ID, 0.5), "skills sync once more"),
            ],
        )
        await _pulse(brain_db, monkeypatch)
        assert web_pulse == []
        assert _stored_mark(brain_db) == high
        assert "0 fresh" in _status(brain_db)

    @pytest.mark.asyncio
    async def test_a_lagging_pair_keeps_todays_thread(
        self, web_pulse, brain_db, monkeypatch, clock
    ):
        # Ten days on, so the stored mark is above the seed and is used.
        clock.advance(days=10)
        today = _days_after(NEW_ID, 10)
        start = reddit_web.Mark(_days_before(today, 6), clock.now - timedelta(days=6))
        brain_db.set_mark(reddit_web.NEWEST_MARK, start.dump())
        _search_returns(
            monkeypatch,
            [
                _cite(today, "skills sync today"),
                _cite(_days_before(today, 4), "skills sync"),
                _cite(_days_before(today, 4.5), "skills sync"),
            ],
        )
        await _pulse(brain_db, monkeypatch)
        assert f"/comments/{today}/" in "\n".join(web_pulse)
        assert _stored_mark(brain_db) == start
        # Today's thread is 1.2 days above the slow-leaning estimate.
        assert ", newest -1.2d" in _status(brain_db)

    @pytest.mark.asyncio
    async def test_a_corroborated_new_high_moves_the_stored_mark(
        self, web_pulse, brain_db, monkeypatch
    ):
        earlier = NOW - timedelta(days=3)
        start = reddit_web.Mark(_days_before(NEW_ID, 3), earlier)
        brain_db.set_mark(reddit_web.NEWEST_MARK, start.dump())
        _search_returns(
            monkeypatch,
            [_cite(NEW_ID, "skills sync"), _cite(_days_before(NEW_ID, 0.5), "x")],
        )
        await _pulse(brain_db, monkeypatch)
        assert _stored_mark(brain_db) == reddit_web.Mark(NEW_ID, NOW)

    @pytest.mark.asyncio
    async def test_failed_search_is_an_outage_not_a_quiet_run(
        self, web_pulse, brain_db, monkeypatch
    ):
        _search_returns(monkeypatch, [])
        await _pulse(brain_db, monkeypatch)
        assert web_pulse == []
        assert _status(brain_db).startswith("web search outage, 0 picks")
        assert "cited no pages" in _status(brain_db)

    @pytest.mark.asyncio
    async def test_one_failed_project_is_not_an_outage(
        self, web_pulse, brain_db, monkeypatch
    ):
        brain_db.upsert_project("other", "o", "r", topics=["x"], subreddits=["a"])

        async def fake(query, *a, **kw):
            # skrills' search works; the other project's fails.
            return [_cite(NEW_ID, "skills sync")] if "skills sync" in query else None

        monkeypatch.setattr(llm_proxy, "search_citations", fake)
        await _pulse(brain_db, monkeypatch)
        status = _status(brain_db)
        assert status.startswith("ok (1 picks")
        assert "1/2 searches failed" in status

    @pytest.mark.asyncio
    async def test_an_unexpected_error_is_logged_with_its_traceback(
        self, web_pulse, brain_db, monkeypatch, caplog
    ):
        monkeypatch.setattr(
            llm_proxy, "search_citations", AsyncMock(side_effect=KeyError("plugins"))
        )
        await _pulse(brain_db, monkeypatch)
        assert _status(brain_db).startswith("web search outage, 0 picks")
        assert "KeyError" in _status(brain_db)
        crashed = [r for r in caplog.records if "crashed" in r.getMessage()]
        assert crashed and crashed[0].exc_info is not None

    @pytest.mark.asyncio
    async def test_no_search_key_keeps_the_retired_status(
        self, web_pulse, brain_db, monkeypatch
    ):
        monkeypatch.delenv("OPENROUTER_API_KEY")
        search = AsyncMock()
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        await _pulse(brain_db, monkeypatch)
        search.assert_not_called()
        assert (
            _status(brain_db)
            == "ok (0 picks; reddit retired; web search not configured)"
        )

    @pytest.mark.asyncio
    async def test_the_balance_floor_is_held_not_an_outage(
        self, web_pulse, brain_db, monkeypatch
    ):
        monkeypatch.setattr(llm_proxy, "search_allowed", AsyncMock(return_value=False))
        search = AsyncMock()
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        await _pulse(brain_db, monkeypatch)
        search.assert_not_called()
        assert _status(brain_db).startswith(
            "web search held, 0 picks (held by the balance floor"
        )

    @pytest.mark.asyncio
    async def test_paid_searches_run_at_most_once_per_interval(
        self, web_pulse, brain_db, monkeypatch, clock
    ):
        search = AsyncMock(return_value=[])
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        await _pulse(brain_db, monkeypatch)
        assert search.await_count == 1
        # A failed search is billed too, so it starts the interval.
        clock.advance(minutes=20)
        await _pulse(brain_db, monkeypatch)
        assert search.await_count == 1
        assert _status(brain_db).startswith(
            "web search held, 0 picks (last web search 20m ago, min interval 60m)"
        )
        clock.advance(minutes=41)
        await _pulse(brain_db, monkeypatch)
        assert search.await_count == 2

    @pytest.mark.asyncio
    async def test_the_query_is_the_first_three_terms(
        self, web_pulse, brain_db, monkeypatch
    ):
        brain_db.upsert_project(
            "skrills",
            "athola",
            "skrills",
            topics=["agent-skills"],
            subreddits=["ClaudeAI"],
            search_terms=["a", "b", "c", "d"],
        )
        search = AsyncMock(return_value=[_cite(NEW_ID)])
        monkeypatch.setattr(llm_proxy, "search_citations", search)
        await _pulse(brain_db, monkeypatch)
        assert search.call_args[0][0] == "Reddit threads: a, b, c"

    @pytest.mark.asyncio
    async def test_a_shared_thread_goes_to_the_better_matching_project(
        self, web_pulse, brain_db
    ):
        # "alpha" is scanned first and matches only a topic (1.0);
        # skrills matches a search term (1.5) and must own the pick.
        alpha = {"slug": "alpha", "topics": ["symlinks"], "subreddits": ["ClaudeAI"]}
        skrills = brain_db.get_project("skrills")
        thread = _cite(NEW_ID, "skills sync with symlinks")
        with patch.object(
            llm_proxy, "search_citations", AsyncMock(return_value=[thread])
        ):
            web = await generators._collect_web_pulse_candidates(
                brain_db, [alpha, skrills], ["ClaudeAI"], 1.0, 10, 10
            )
        assert web.candidates[NEW_ID][0]["slug"] == "skrills"

    @pytest.mark.asyncio
    async def test_undelivered_picks_stay_unseen(
        self, web_pulse, brain_db, monkeypatch, clock
    ):
        async def refuse(text):
            return False

        monkeypatch.setattr("telegram.notify", refuse)
        _search_returns(monkeypatch, [_cite(NEW_ID, "skills sync")])
        await _pulse(brain_db, monkeypatch)
        assert not brain_db.is_seen("reddit_pulse", NEW_ID, "skrills")

    @pytest.mark.asyncio
    async def test_the_header_window_is_capped(self, web_pulse, brain_db, monkeypatch):
        _search_returns(monkeypatch, [_cite(NEW_ID, "skills sync")])
        await _pulse(brain_db, monkeypatch, web_max_age_days=90)
        msg = "\n".join(web_pulse)
        assert "10d, via web search" in msg and "90d" not in msg
