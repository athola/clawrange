"""Sources and ranking of a research run, from the LLM reply to the text the
owner reads."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

import llm
import research
import research_router
from research import Finding

PROSE = "A sentence about what teams pay for this. " * 60
SOURCES = [f"https://src{i}.example/a" for i in range(3)]


def _finding(channel: str, url: str, title: str = "t", **kw) -> Finding:
    return Finding(
        source=kw.pop("source", channel),
        channel=channel,
        title=title,
        url=url,
        relevance=kw.pop("relevance", 0.5),
        summary=kw.pop("summary", "s"),
        **kw,
    )


@pytest.fixture
def web_reply(monkeypatch):
    """The real web-search path, with only the provider's HTTP call faked."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr(llm, "_check_openrouter_balance", AsyncMock(return_value=50.0))
    message = {
        "content": PROSE,
        "annotations": [
            {"type": "url_citation", "url_citation": {"url": u, "title": u[8:12]}}
            for u in SOURCES
        ],
    }

    async def call(*args, **kwargs):
        return httpx.Response(200, json={"choices": [{"message": message}]})

    monkeypatch.setattr(llm, "_call_provider", call)


class TestSourcesSurvive:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("fetch", [research._fetch_web, research._fetch_triz])
    async def test_a_long_answer_keeps_every_cited_url(self, web_reply, fetch):
        [finding] = await fetch("what teams pay")
        assert finding.summary.startswith("A sentence about")
        for url in SOURCES:
            assert url in finding.summary

    @pytest.mark.asyncio
    async def test_the_heartbeat_reply_shows_them_behind_better_ranked_hits(
        self, web_reply, monkeypatch
    ):
        repos = [
            _finding("code", f"https://github.com/o/r{i}", f"r{i}", relevance=0.9)
            for i in range(10)
        ]
        monkeypatch.setattr(research, "_fetch_github", AsyncMock(return_value=repos))
        monkeypatch.setattr(research, "_fetch_reddit", AsyncMock(return_value=[]))
        text = await research_router._try_research_task(
            "Search the web for articles on what teams pay"
        )
        assert text is not None
        assert "https://github.com/o/r0" in text
        assert "A sentence about" in text
        for url in SOURCES:
            assert url in text

    def test_no_link_is_cut_in_half_or_listed_twice(self):
        head = "x" * 1470 + " [a](https://one.example/wiki/A_(b)) "
        out = research._summary(
            head
            + "https://two.example/"
            + "p" * 200
            + ". https://one.example/wiki/A_(b)"
        )
        assert out.count("https://one.example/wiki/A_(b)") == 1
        assert out.endswith("\n- https://two.example/" + "p" * 200)

    def test_a_short_answer_is_untouched(self):
        assert research._summary("see https://a.example.") == "see https://a.example."


class TestConfidence:
    TOPIC = "best ways to run sqlite vector search in production today"

    def test_two_summaries_of_one_topic_do_not_corroborate_each_other(self):
        """Both are titled after the topic, whatever they say."""
        found = [
            _finding("discourse", "", f"Web discourse: {self.TOPIC}"),
            _finding("triz", "", f"TRIZ analogies: {self.TOPIC}"),
        ]
        out = research.flag_confidence(found)
        assert [f["confidence"] for f in out] == ["low", "low"]

    def test_a_summary_does_not_back_a_linked_finding(self):
        found = [
            _finding("discourse", "https://a.example/1", self.TOPIC),
            _finding("triz", "", self.TOPIC),
        ]
        assert research.flag_confidence(found)[0]["confidence"] == "low"

    def test_a_linked_finding_does_not_lift_a_summary(self):
        """The bonus ranks findings too, so it must be 0 on both sides."""
        page = _finding("discourse", "https://a.example/1", self.TOPIC)
        summary = _finding("triz", "", self.TOPIC)
        for one in (page, summary):
            assert research.compute_triangulation_bonus(one, [page, summary]) == 0

    def test_the_same_page_from_two_channels_does(self):
        """Deduplicating by URL leaves one copy: the best corroboration there
        is must not disappear with the other."""
        url = "https://github.com/o/r"
        [merged] = research.deduplicate(
            [_finding("discourse", url, "Look at this"), _finding("code", url, "o/r")]
        )
        [out] = research.flag_confidence([merged])
        assert out["confidence"] == "medium"
        assert out["metadata"]["also_in"] == ["code"]


class TestReturnedOrder:
    @pytest.mark.asyncio
    async def test_relevance_is_what_the_findings_were_ranked_by(self, monkeypatch):
        """A reader that sorts by relevance must not undo the ranking."""
        found = [
            _finding("code", "https://a.example/1", "plain", relevance=0.6),
            _finding(
                "code",
                "https://a.example/2",
                "starred",
                relevance=0.55,
                source="github",
                metadata={"stars": 5000},
            ),
        ]
        monkeypatch.setattr(research, "_fetch_github", AsyncMock(return_value=found))
        result = await research.orchestrate_research("q", channels=["code"])
        out = result["findings"]
        assert [f["title"] for f in out] == ["starred", "plain"]
        assert sorted(out, key=lambda f: -f["relevance"]) == out
        assert out[0]["relevance"] > out[1]["relevance"]


@pytest.mark.asyncio
async def test_arxiv_is_asked_for_the_best_matches(monkeypatch):
    """arXiv ORs the words of a topic, so newest-first returned papers that
    share one common word with it."""
    asked: list[dict] = []

    async def get(self, url, **kwargs):
        asked.append(kwargs.get("params") or {})
        request = httpx.Request("GET", url)
        return httpx.Response(
            200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>', request=request
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    await research._fetch_academic("sqlite vector search")
    arxiv = next(p for p in asked if "sortBy" in p)
    assert arxiv["sortBy"] == "relevance"
