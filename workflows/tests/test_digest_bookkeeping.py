"""What a digest, pulse or CRM run records, and when: only what really
happened (a search that was answered, a report that arrived)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import reddit_search
import reddit_web
import scheduler
import telegram
from crm.sqlite_adapter import SQLiteCRM
from generators import crm_jobs, morning, pulse
from reddit_search import RedditPost
from tests.helpers import crm_profile


def _post(i: str, sub: str) -> RedditPost:
    return RedditPost(
        id=i,
        url=f"https://reddit.com/r/{sub}/comments/{i}",
        title="mcp server",
        subreddit=sub,
        score=5,
        comments=1,
        created_utc="2026-01-01T00:00:00+00:00",
    )


def _project(db, slug: str, sub: str) -> None:
    db.upsert_project(
        slug, "o", slug, topics=[], subreddits=[sub], search_terms=["mcp"], posture=""
    )


@pytest.fixture
def wire(monkeypatch):
    """Reddit, the other channels and Telegram, all faked."""
    w = SimpleNamespace(curated=[], everywhere=[], sent=[], ok=True)

    async def deliver(text):
        w.sent.append(text)
        return (1, 1) if w.ok else (0, 1)

    monkeypatch.setattr(reddit_search, "retired", lambda: False)
    monkeypatch.setattr(
        reddit_search,
        "search_subreddits",
        AsyncMock(side_effect=lambda *a, **k: w.curated),
    )
    monkeypatch.setattr(
        reddit_search, "search_all", AsyncMock(side_effect=lambda *a, **k: w.everywhere)
    )
    monkeypatch.setattr(
        morning.rundown, "gather_other_channels", AsyncMock(return_value=([], []))
    )
    monkeypatch.setattr(morning.rundown, "synthesize", AsyncMock(return_value=None))
    monkeypatch.setattr(telegram, "notify_long", deliver)
    monkeypatch.setattr(pulse, "_LAST_HOT_PULSE_DELIVERY_AT", None)
    return w


async def _digest(db) -> None:
    await morning.morning_digest_generator(db, extra_subreddits=[])


def _impressions(db) -> int:
    return sum(r["impressions"] for r in db.list_subreddit_stats())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scores", "starred"),
    [
        ([0, 0, 0], []),  # new posts: twice a median of 0 is no bar at all
        ([1, 1, 4], []),
        ([1, 1, 5], ["b2"]),
        # One post found by three queries is one sample, not three.
        ([9], []),
        ([2, 2, 2, 9], ["b3"]),
    ],
)
async def test_a_popular_pick_needs_real_points(brain_db, wire, scores, starred):
    brain_db.upsert_project(
        "p", "o", "p", topics=[], subreddits=["x"], search_terms=["q1", "q2", "q3"]
    )
    for i, score in enumerate(scores):
        post = _post(f"b{i}", "x")
        post.title, post.score = f"other {i}", score
        wire.curated.append(post)
    await _digest(brain_db)
    assert [f"b{i}" for i in range(len(scores)) if f"/b{i})" in wire.sent[-1]] == (
        starred
    )


@pytest.mark.asyncio
async def test_the_coverage_report_escapes_names(brain_db, wire):
    _project(brain_db, "my_tool", "x")
    for sub in ("AI_Agents", "one_hit"):
        for _ in range(5 if sub == "AI_Agents" else 1):
            brain_db.record_subreddit_hit(sub, "my_tool")
    await _digest(brain_db)
    report = wire.sent[-1]
    assert "Newly promoted to curated: r/ai\\_agents → my\\_tool" in report
    assert "r/one\\_hit → my\\_tool (1 hits)" in report


@pytest.mark.asyncio
async def test_a_promotion_waits_for_the_report_that_names_it(brain_db, wire):
    """A failed send used to promote anyway: the project's list changed and
    no later report ever said so."""
    _project(brain_db, "p", "x")
    brain_db.upsert_schedule("morning_digest", "MD", "morning_digest", "0 8 * * *")
    for _ in range(5):
        brain_db.record_subreddit_hit("newsub", "p")

    def subs() -> str:
        return str(brain_db.get_project("p")["subreddits"])

    wire.ok = False
    await _digest(brain_db)
    assert "Newly promoted to curated: r/newsub → p" in wire.sent[-1]
    assert "newsub" not in subs()
    assert "0 promoted" in brain_db.get_schedule("morning_digest")["last_status"]

    wire.ok = True
    await _digest(brain_db)
    assert "Newly promoted to curated: r/newsub → p" in wire.sent[-1]
    assert "newsub" in subs()

    await _digest(brain_db)
    assert "Newly promoted" not in wire.sent[-1]


@pytest.mark.asyncio
async def test_a_post_appears_once_per_digest_and_never_again(brain_db, wire):
    """Two projects matched the same post: it was a pick for one and
    "emerging" for the other, and came back the next day."""
    _project(brain_db, "a", "suba")
    _project(brain_db, "b", "subb")
    wire.curated = [_post("zz1", "subb")]
    wire.everywhere = [_post("zz1", "subb"), _post("zz2", "elsewhere")]
    await _digest(brain_db)
    listed = [ln for ln in wire.sent[-1].splitlines() if ln.startswith("  •")]
    assert sorted(ln[-4:-1] for ln in listed) == ["zz1", "zz2"]
    await _digest(brain_db)
    assert "comments/zz" not in wire.sent[-1]


@pytest.mark.asyncio
async def test_a_digest_without_reddit_records_no_impressions(
    brain_db, wire, monkeypatch
):
    _project(brain_db, "p", "x")
    monkeypatch.setattr(reddit_search, "retired", lambda: True)
    await _digest(brain_db)
    assert _impressions(brain_db) == 0

    async def refused(*args, health, **kwargs):
        health.record(403)
        return []

    monkeypatch.setattr(reddit_search, "retired", lambda: False)
    monkeypatch.setattr(reddit_search, "search_subreddits", refused)
    await _digest(brain_db)
    assert _impressions(brain_db) == 0


@pytest.mark.asyncio
async def test_a_pulse_records_impressions_only_for_a_search_that_ran(
    brain_db, wire, monkeypatch
):
    _project(brain_db, "p", "x")

    async def run_pulse() -> int:
        await pulse.hot_pulse_generator(
            brain_db, extra_subreddits=[], quiet_hours_start=0, quiet_hours_end=0
        )
        return _impressions(brain_db)

    monkeypatch.setattr(reddit_search, "retired", lambda: True)
    monkeypatch.setattr(reddit_web, "configured", lambda: False)
    assert await run_pulse() == 0

    web = AsyncMock(
        return_value=pulse._PulseScan({}, "web search", "held", "10d", held=True)
    )
    monkeypatch.setattr(reddit_web, "configured", lambda: True)
    monkeypatch.setattr(pulse, "_collect_web_pulse_candidates", web)
    assert await run_pulse() == 0
    web.return_value = pulse._PulseScan({}, "web search", "down", "10d", outage=True)
    assert await run_pulse() == 0
    web.return_value = pulse._PulseScan({}, "web search", "ok", "10d")
    assert await run_pulse() == 1


@pytest.mark.asyncio
async def test_a_pulse_with_an_unreadable_window_says_so(brain_db, wire):
    """It searched the past week instead, and each fire looked like a hit."""
    _project(brain_db, "p", "x")
    brain_db.upsert_schedule("hot_pulse", "HP", "hot_pulse", "0 * * * *")
    wire.curated = [_post("zz1", "x")]
    await pulse.hot_pulse_generator(
        brain_db, window="1 day", quiet_hours_start=0, quiet_hours_end=0
    )
    status = brain_db.get_schedule("hot_pulse")["last_status"]
    assert status.startswith("error: window: since must look like")
    assert wire.sent == []


@pytest.fixture
def crm(tmp_path):
    c = SQLiteCRM(str(tmp_path / "crm.db"))
    c.init()
    c.upsert(
        "leads", [{"name": "A_b*", "email": "a_b@x.com", "status": "in_talks"}], "email"
    )
    return c


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queries", "start", "names"),
    [
        (["nope_a", "nope_b"], "error: no query worked", "2 queries, 2 failed"),
        (["new_leads_count", "nope_a"], "delivered 1/1", "2 queries, 1 failed"),
        (["new_leads_count"], "delivered 1/1", "(1 queries)"),
    ],
)
async def test_the_crm_digest_status_counts_failed_queries(
    brain_db, wire, crm, queries, start, names
):
    brain_db.upsert_schedule("cd", "CD", "crm_digest", "0 8 * * *")
    await crm_jobs.crm_digest_generator(
        brain_db, queries=queries, profile=crm_profile(), crm=crm, schedule_id="cd"
    )
    status = brain_db.get_schedule("cd")["last_status"]
    assert status.startswith(start) and names in status


@pytest.mark.asyncio
async def test_an_undelivered_crm_digest_is_retried_even_when_every_query_failed(
    brain_db, wire, crm
):
    """The boot catch-up re-runs a failed delivery, not an error."""
    brain_db.upsert_schedule("cd", "CD", "crm_digest", "0 8 * * *")
    wire.ok = False
    await crm_jobs.crm_digest_generator(
        brain_db, queries=["nope"], profile=crm_profile(), crm=crm, schedule_id="cd"
    )
    status = brain_db.get_schedule("cd")["last_status"]
    assert scheduler.status_kind(status) == "delivery_failed"


@pytest.mark.asyncio
async def test_lead_data_cannot_break_the_crm_digest_markdown(brain_db, wire, crm):
    await crm_jobs.crm_digest_generator(
        brain_db,
        queries=["leads_by_status", "nope_a"],
        profile=crm_profile(),
        crm=crm,
    )
    header, _, body = wire.sent[-1].partition("\n\n")
    assert header == "*CRM digest*"
    assert "in\\_talks" in body and "nope\\_a" in body
    assert "_" not in body.replace("\\_", "")
