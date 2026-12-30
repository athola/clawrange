"""Hot pulse: Markdown safety, message splitting, capped marking, health."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

import reddit_search
from generators import pulse
from reddit_search import RedditPost

# The fixture below swaps it out per test; this is the real one.
REAL_IS_QUIET_HOURS = pulse._is_quiet_hours


@pytest.fixture(autouse=True)
def _pulse_state(monkeypatch, brain_db):
    monkeypatch.setattr(pulse, "_is_quiet_hours", lambda *a, **kw: False)
    monkeypatch.setattr(pulse, "_HOT_PULSE_IN_QUIET_HOURS", False)
    monkeypatch.setattr(pulse, "_LAST_HOT_PULSE_DELIVERY_AT", None)
    brain_db.upsert_project(
        "p1",
        "o",
        "r",
        topics=["claude code plugin"],
        subreddits=["ClaudeAI"],
        search_terms=["claude code plugin"],
    )
    brain_db.upsert_schedule("hot_pulse", "hp", "hot_pulse", "*/5 * * * *")


def _post(i: int, title: str | None = None) -> RedditPost:
    return RedditPost(
        id=f"id{i}",
        url=f"https://reddit.com/r/ClaudeAI/comments/id{i}/x",
        title=title or f"claude code plugin question number {i} " + "word " * 12,
        subreddit="ClaudeAI",
        score=10 + i,
        comments=1,
        created_utc="2026-05-09T17:55:00+00:00",
    )


def _wire(monkeypatch, posts, sent):
    async def fake_search(*a, **kw):
        return posts

    async def fake_notify(text):
        sent.append(text)
        return True

    monkeypatch.setattr("reddit_search.search_subreddits", fake_search)
    monkeypatch.setattr("telegram.notify", fake_notify)


@pytest.mark.asyncio
async def test_title_cannot_break_or_inject_markdown_link(monkeypatch, brain_db):
    sent: list[str] = []
    evil = "claude code plugin](http://evil.test) *bold* _x_ [y"
    _wire(monkeypatch, [_post(1, evil)], sent)
    await pulse.hot_pulse_generator(brain_db)
    msg = "\n".join(sent)
    assert msg.count("](") == 1
    assert "evil.test)](" not in msg and "*bold*" not in msg


@pytest.mark.asyncio
async def test_long_pulse_is_split_and_nothing_over_limit(monkeypatch, brain_db):
    sent: list[str] = []
    _wire(monkeypatch, [_post(i) for i in range(25)], sent)
    await pulse.hot_pulse_generator(brain_db)
    assert len(sent) > 1
    assert all(len(m) <= 4096 for m in sent)
    assert all(brain_db.is_seen("reddit_pulse", f"id{i}", "p1") for i in range(25))


@pytest.mark.asyncio
async def test_only_rendered_picks_are_marked_seen(monkeypatch, brain_db):
    sent: list[str] = []
    _wire(monkeypatch, [_post(i) for i in range(5)], sent)
    await pulse.hot_pulse_generator(brain_db, max_per_project=2)
    msg = "\n".join(sent)
    rendered = [i for i in range(5) if f"/id{i}/" in msg]
    assert len(rendered) == 2
    for i in range(5):
        assert brain_db.is_seen("reddit_pulse", f"id{i}", "p1") == (i in rendered)


@pytest.mark.asyncio
async def test_partial_delivery_marks_nothing_and_records_failure(
    monkeypatch, brain_db
):
    monkeypatch.setattr(
        "telegram.notify_long", AsyncMock(return_value=(1, 2)), raising=True
    )

    async def fake_search(*a, **kw):
        return [_post(1)]

    monkeypatch.setattr("reddit_search.search_subreddits", fake_search)
    await pulse.hot_pulse_generator(brain_db)
    assert not brain_db.is_seen("reddit_pulse", "id1", "p1")
    assert brain_db.get_schedule("hot_pulse")["last_status"].startswith(
        "FAILED telegram 1/2"
    )


@pytest.mark.asyncio
async def test_reddit_outage_is_visible_in_status(monkeypatch, brain_db):
    seen_kwargs: dict = {}

    async def blocked(*a, **kw):
        seen_kwargs.update(kw)
        for _ in range(3):
            kw["health"].record(403)
        return []

    monkeypatch.setattr("reddit_search.search_subreddits", blocked)
    monkeypatch.setattr("telegram.notify", AsyncMock(return_value=True))
    await pulse.hot_pulse_generator(brain_db)
    assert isinstance(seen_kwargs["health"], reddit_search.SearchHealth)
    assert seen_kwargs["feed_fallback"] is True
    status = brain_db.get_schedule("hot_pulse")["last_status"]
    assert status.startswith("reddit outage") and "403" in status


@pytest.mark.asyncio
async def test_a_search_that_crashes_before_any_request_is_an_outage(
    monkeypatch, brain_db
):
    async def crash(*a, **kw):
        raise TypeError("bad argument")

    monkeypatch.setattr("reddit_search.search_subreddits", crash)
    await pulse.hot_pulse_generator(brain_db)
    status = brain_db.get_schedule("hot_pulse")["last_status"]
    assert status.startswith("reddit outage")
    assert "1/1 searches failed: TypeError" in status


@pytest.mark.asyncio
async def test_the_default_window_covers_a_two_hour_schedule(monkeypatch, brain_db):
    windows: list[str] = []

    async def fake_search(*a, **kw):
        windows.append(kw["since"])
        return []

    monkeypatch.setattr("reddit_search.search_subreddits", fake_search)
    await pulse.hot_pulse_generator(brain_db)
    assert reddit_search._parse_since_hours(windows[0]) > 2


@pytest.mark.asyncio
async def test_names_with_underscores_are_escaped(monkeypatch, brain_db):
    brain_db.upsert_project(
        "p1",
        "o",
        "my_tool",
        topics=[],
        subreddits=["AI_Agents"],
        search_terms=["snake_case"],
    )
    post = _post(1, "about snake_case")
    post.subreddit = "AI_Agents"
    sent: list[str] = []
    _wire(monkeypatch, [post], sent)
    await pulse.hot_pulse_generator(brain_db)
    msg = "\n".join(sent)
    assert "(o/my\\_tool)" in msg
    assert "r/AI\\_Agents" in msg
    assert 'Category: "snake\\_case"' in msg
    assert 'matched "snake\\_case"' in msg


@pytest.mark.asyncio
async def test_a_delivery_starts_the_throttle(monkeypatch, brain_db):
    sent: list[str] = []
    _wire(monkeypatch, [_post(1)], sent)
    await pulse.hot_pulse_generator(brain_db)
    _wire(monkeypatch, [_post(2)], sent)
    await pulse.hot_pulse_generator(brain_db)
    assert len(sent) == 1


@pytest.mark.parametrize("override", ["America/Chicago", None])
def test_quiet_hours_follow_the_configured_window_and_zone(
    monkeypatch, brain_db, override
):
    """00:00 to 05:00 in Chicago is 06:00 to 11:00 UTC in January."""
    monkeypatch.setattr(pulse, "_is_quiet_hours", REAL_IS_QUIET_HOURS)
    zone = "Asia/Tokyo" if override else "America/Chicago"
    monkeypatch.setattr("tenant_profile.operator_timezone", lambda *a, **k: zone)
    settings = pulse._PulseSettings(
        window="3h",
        min_relevance=1.0,
        min_delivery_interval_minutes=15,
        quiet_hours_start=0,
        quiet_hours_end=5,
        quiet_hours_tz=override,
        web_max_age_days=10,
        web_max_results=10,
        web_min_interval_minutes=60,
    )
    gated = [
        pulse._pulse_gated(
            brain_db,
            datetime(2026, 1, 15, hour, 30, tzinfo=UTC),
            "hot_pulse",
            settings,
        )
        for hour in (4, 7, 10, 11)
    ]
    assert gated == [False, True, True, False]
