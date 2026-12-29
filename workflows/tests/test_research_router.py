"""What a routed heartbeat task reports, and which tasks are not routed."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import digest
import github_search
import reddit_search
import research
import research_router
from reddit_search import RedditPost


@pytest.fixture
def project(brain_db):
    return brain_db.upsert_project(
        "p", "o", "p", topics=[], subreddits=["x"], search_terms=[], posture=""
    )


def _repo(i: int) -> github_search.GitHubRepo:
    return github_search.GitHubRepo(
        id=i, full_name=f"o/r{i}", url=f"https://github.com/o/r{i}", stars=100 - i
    )


def _issue(i: int) -> github_search.GitHubIssue:
    return github_search.GitHubIssue(
        id=i,
        number=i,
        title=f"issue {i}",
        url=f"https://github.com/o/tool/issues/{i}",
        state="open",
        repository="o/tool",
    )


@pytest.mark.asyncio
async def test_a_second_github_scan_shows_the_next_results(
    brain_db, project, monkeypatch
):
    monkeypatch.setattr(
        github_search,
        "search_repos",
        AsyncMock(return_value=[_repo(i) for i in range(10)]),
    )
    monkeypatch.setattr(
        github_search,
        "search_issues",
        AsyncMock(return_value=[_issue(i) for i in range(1, 9)]),
    )

    async def scan() -> str:
        out = await research_router._try_marketing_scan(
            "Scan github for p: x", brain_db
        )
        assert out is not None
        return out

    first, second = await scan(), await scan()
    assert "https://github.com/o/r0" in first and "o/r5" not in first
    assert "o/tool#1" in first and "https://github.com/o/tool/issues/1" in first
    assert "https://github.com/o/r5" in second and "o/r0" not in second
    assert "o/tool#8" in second and "o/tool#1\n" not in second
    assert await scan() == "GitHub scan for p: no new repos or issues found."


@pytest.mark.asyncio
async def test_a_second_reddit_scan_shows_the_next_results(
    brain_db, project, monkeypatch
):
    posts = [
        RedditPost(
            id=f"a{i}z",
            url=f"https://reddit.com/r/x/comments/a{i}z",
            title=f"post {i}",
            subreddit="x",
            score=1,
            comments=1,
            created_utc="2026-01-01T00:00:00+00:00",
        )
        for i in range(10)
    ]
    monkeypatch.setattr(reddit_search, "retired", lambda: False)
    monkeypatch.setattr(
        reddit_search, "search_subreddits", AsyncMock(return_value=posts)
    )
    runs = [
        await research_router._try_marketing_scan("Scan reddit for p: x", brain_db)
        for _ in range(3)
    ]
    first, second, third = (str(r) for r in runs)
    assert "a0z" in first and "a9z" not in first
    assert "a9z" in second and "a0z" not in second
    assert "a9z" not in third and "a0z" not in third


@pytest.mark.asyncio
async def test_a_draft_that_mentions_research_is_not_researched(monkeypatch):
    run = AsyncMock(return_value={"findings": [], "errors": {}})
    monkeypatch.setattr(research, "orchestrate_research", run)
    out = await research_router._try_research_task(
        "[DRAFT] Reply on r/x: Research on reddit about MCP servers, any papers?"
    )
    assert out is None
    run.assert_not_called()


@pytest.mark.asyncio
async def test_a_scan_looks_past_the_ten_most_starred(brain_db, project, monkeypatch):
    """The search always returns the same top results first."""

    async def repos(query, min_stars=0, limit=25):
        return [_repo(i) for i in range(30)][:limit]

    monkeypatch.setattr(github_search, "search_repos", repos)
    monkeypatch.setattr(github_search, "search_issues", AsyncMock(return_value=[]))
    outs = [
        await research_router._try_marketing_scan("Scan github for p: x", brain_db)
        for _ in range(3)
    ]
    assert "https://github.com/o/r10" in (outs[2] or "")


@pytest.mark.parametrize(
    ("text", "links"),
    [
        (
            "[[1]](https://a.com/1)[[2]](https://b.com/2)",
            ["https://a.com/1", "https://b.com/2"],
        ),
        (
            "[a](https://a.com/x)[b](https://b.com/y)",
            ["https://a.com/x", "https://b.com/y"],
        ),
        ("see `https://a.com/x`.", ["https://a.com/x"]),
        ("(https://a.com/x_(y))", ["https://a.com/x_(y)"]),
    ],
)
def test_links_that_touch_other_markup_stay_whole(text, links):
    assert research_router.links_in(text) == links


@pytest.mark.asyncio
async def test_a_long_result_keeps_its_web_sources_in_the_digest(monkeypatch):
    """The digest cuts a result at its end, where the sources are."""
    sources = [f"https://source.example/{i}/{'p' * 150}" for i in range(4)]
    found = [
        {
            "channel": "code",
            "title": "t" * 90,
            "url": f"https://a.example/{i}/{'u' * 200}",
            "summary": "",
        }
        for i in range(12)
    ]
    text = "w" * 1500 + "\nSources:\n" + "\n".join(sources)
    web = {"channel": "discourse_web", "title": "Web", "url": "", "summary": text}

    async def orchestrate(*a, **k):
        return {"findings": [*found, web], "errors": {}}

    monkeypatch.setattr(research, "orchestrate_research", orchestrate)
    out = await research_router._try_research_task("research reddit threads on x")
    assert out is not None
    assert all(url in out[: digest.DIGEST_RESULT_LIMIT] for url in sources)
    assert out.count("https://a.example/") >= 3
