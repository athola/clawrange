"""Multi-source research orchestrator.

Ports a focused subset of `tome`'s synthesis logic into the
workflows service so the assistant can call a single endpoint and get
ranked, deduplicated, citation-bearing findings across Reddit,
GitHub, web search, academic indexes and TRIZ analogies. The shape of
`Finding`, the dedup rules, the authority bonuses, and the
triangulation bonus all mirror the tome plugin so future
cross-pollination is cheap.

Channels (the default request runs the first three):
- discourse: Reddit subreddits; while Reddit is retired, Reddit threads a
  site-limited web search cites (TR-029)
- code: GitHub repos
- discourse_web (alias 'web'): web search via the proxy's OpenRouter
  `:online` tier
- academic: arXiv and Semantic Scholar
- triz: cross-domain analogies via the same web-search tier

The orchestrator runs the requested channel fetchers in parallel,
compresses each channel into Finding lists, merges, ranks, and
returns a single ordered list with confidence flags.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

import llm
import reddit_search
import reddit_web
import tenant_profile
from errors import UpstreamError, describe
from github_search import search_repos
from reddit_search import search_subreddits

logger = logging.getLogger("clawrange.research")


def _current_year() -> int:
    return datetime.now(tz=UTC).year


# Same thresholds as tome.synthesis.merger
_PUNCTUATION_RE = re.compile(r"[^\w\s]")
_JACCARD_THRESHOLD_CROSS_CHANNEL = 0.6
_TRIANGULATION_CAP = 0.15
_TRIANGULATION_PER_CHANNEL = 0.05

# ─── Finding model ────────────────────────────────────────────────


@dataclass
class Finding:
    """A single research finding from a channel.

    Mirrors `tome.models.Finding` so we can interop with future
    tome-driven sessions without translation.
    """

    source: str
    channel: str
    title: str
    url: str
    relevance: float
    summary: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.relevance = max(0.0, min(1.0, self.relevance))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ─── Deduplication ────────────────────────────────────────────────


def deduplicate(findings: list[Finding]) -> list[Finding]:
    """Remove duplicates by URL, keeping the higher-relevance one.

    Findings with empty URLs are kept as-is (no dedup key). The kept copy
    names the other channels that returned the page in
    ``metadata["also_in"]``: that is corroboration, and dropping it would
    make a page two channels found read as single-source.
    """
    best: dict[str, Finding] = {}
    channels: dict[str, set[str]] = {}
    no_url: list[Finding] = []
    for f in findings:
        if not f.url:
            no_url.append(f)
            continue
        channels.setdefault(f.url, set()).add(f.channel)
        if f.url not in best or f.relevance > best[f.url].relevance:
            best[f.url] = f
    seen: dict[str, bool] = {}
    out: list[Finding] = []
    for f in findings:
        if not f.url:
            continue
        if f.url not in seen and best[f.url] is f:
            seen[f.url] = True
            if others := channels[f.url] - {f.channel}:
                f.metadata["also_in"] = sorted(others)
            out.append(f)
    out.extend(no_url)
    return out


def merge_findings(channel_results: list[list[Finding]]) -> list[Finding]:
    """Flatten and dedupe by URL across channels."""
    flat: list[Finding] = []
    for ch in channel_results:
        flat.extend(ch)
    return deduplicate(flat)


# ─── Scoring ─────────────────────────────────────────────────────


def compute_relevance_score(f: Finding) -> float:
    """Composite relevance: base + authority + recency, capped at 1.0.

    Authority bonuses (channel-specific):
    - github: stars > 1000 -> +0.1, > 5000 -> +0.2
    - hn: score > 100 -> +0.1, > 500 -> +0.2
    - arxiv/academic: citations > 50 -> +0.1, > 200 -> +0.2
    - reddit: score > 50 -> +0.05, > 200 -> +0.1

    Recency bonus: metadata "year" within 2 calendar years -> +0.05.
    """
    score = f.relevance
    src = f.source.lower()
    meta = f.metadata or {}

    if src == "github":
        stars = int(meta.get("stars", 0) or 0)
        if stars > 5000:
            score += 0.2
        elif stars > 1000:
            score += 0.1
    elif src == "hn":
        s = int(meta.get("score", 0) or 0)
        if s > 500:
            score += 0.2
        elif s > 100:
            score += 0.1
    elif src in ("arxiv", "academic", "semantic_scholar"):
        c = int(meta.get("citations", 0) or 0)
        if c > 200:
            score += 0.2
        elif c > 50:
            score += 0.1
    elif src == "reddit":
        s = int(meta.get("score", 0) or 0)
        if s > 200:
            score += 0.1
        elif s > 50:
            score += 0.05

    year = meta.get("year")
    if year is not None and (_current_year() - int(year or 0)) <= 2:
        score += 0.05

    return min(score, 1.0)


def compute_triangulation_bonus(finding: Finding, all_findings: list[Finding]) -> float:
    """Bonus for findings corroborated across other channels.

    Each additional corroborating channel adds 0.05, capped at 0.15.
    Corroboration is the same page from another channel, or Jaccard overlap
    >= 0.6 on normalized titles. A finding without a URL neither gets nor
    gives any: it is an LLM summary titled after the topic, so two of them
    would always agree while neither has a source.
    """
    target = set(_PUNCTUATION_RE.sub("", finding.title.lower()).split())
    if not target or not finding.url:
        return 0.0

    corroborating: set[str] = set(finding.metadata.get("also_in") or [])
    for other in all_findings:
        if other is finding or not other.url:
            continue
        if other.channel == finding.channel:
            continue
        other_words = set(_PUNCTUATION_RE.sub("", other.title.lower()).split())
        if not other_words:
            continue
        if (
            len(target & other_words) / len(target | other_words)
            >= _JACCARD_THRESHOLD_CROSS_CHANNEL
        ):
            corroborating.add(other.channel)

    return min(len(corroborating) * _TRIANGULATION_PER_CHANNEL, _TRIANGULATION_CAP)


def rank_findings(findings: list[Finding]) -> list[Finding]:
    """Return findings sorted by composite relevance, descending."""
    return sorted(findings, key=compute_relevance_score, reverse=True)


def flag_confidence(findings: list[Finding]) -> list[dict[str, Any]]:
    """Annotate findings with a confidence flag, as dicts.

    ``relevance`` in the result is the composite score the findings were
    ranked by, so a reader that sorts by it gets the same order.

    - high: corroborated by 2+ other channels
    - medium: corroborated by 1 other channel
    - low: single-source (research best practice flags these as
      "needs verification")
    """
    out: list[dict[str, Any]] = []
    for f in findings:
        bonus = compute_triangulation_bonus(f, findings)
        if bonus >= 2 * _TRIANGULATION_PER_CHANNEL:
            confidence = "high"
        elif bonus >= _TRIANGULATION_PER_CHANNEL:
            confidence = "medium"
        else:
            confidence = "low"
        d = f.to_dict()
        d["confidence"] = confidence
        d["relevance"] = round(compute_relevance_score(f), 3)
        out.append(d)
    return out


# ─── Channel health ──────────────────────────────────────────────


def channel_health() -> dict[str, dict[str, Any]]:
    """Report per-channel configuration status.

    The /research endpoint returns empty findings when a channel
    isn't configured; this report tells operators *why* (e.g.
    GITHUB_PAT not set) so they can fix the actual gap rather than
    chase phantom logic bugs. ``configured`` says its keys are set,
    ``usable`` that it can answer: Reddit and GitHub also do without keys.
    """

    report: dict[str, dict[str, Any]] = {}

    # discourse / Reddit
    reddit_configured = reddit_search.has_credentials()
    report["discourse"] = {
        "source": "reddit",
        "configured": reddit_configured,
    }
    if reddit_search.retired() and reddit_web.configured():
        report["discourse"] = {
            "source": "reddit-web-search",
            "configured": True,
            "reason": "Reddit is retired; threads come from a site-limited "
            "web search (TR-029)",
        }
    elif reddit_search.retired():
        report["discourse"]["reason"] = reddit_search.RETIRED_REASON
    elif not reddit_configured:
        report["discourse"]["reason"] = (
            "REDDIT_CLIENT_ID/SECRET/USERNAME/PASSWORD not set; "
            "using the keyless fallback (REDDIT_PUBLIC_FALLBACK)"
        )

    # code / GitHub
    github_configured = bool(os.getenv("GITHUB_PAT"))
    report["code"] = {
        "source": "github",
        "configured": github_configured,
    }
    if not github_configured:
        report["code"]["reason"] = (
            "GITHUB_PAT not set; GitHub search runs without it at a lower rate limit"
        )

    # discourse_web: the proxy's search tier (OpenRouter `:online`). The
    # claude-sub bridge has no tools, so it cannot stand in for search.
    web_configured = bool(os.getenv("OPENROUTER_API_KEY"))
    web_reason = "OPENROUTER_API_KEY not set (web search uses OpenRouter :online)"
    report["discourse_web"] = {
        "source": "openrouter-online",
        "configured": web_configured,
    }
    if not web_configured:
        report["discourse_web"]["reason"] = web_reason

    # academic: public arXiv + Semantic Scholar APIs, no key needed.
    report["academic"] = {"source": "arxiv+semantic_scholar", "configured": True}

    # triz: a web-search call through the proxy, so the same key.
    report["triz"] = {"source": "openrouter-online", "configured": web_configured}
    if not web_configured:
        report["triz"]["reason"] = web_reason

    for entry in report.values():
        entry["usable"] = entry["configured"]
    report["code"]["usable"] = True
    if not reddit_search.retired():
        report["discourse"]["usable"] = True
    return report


# ─── Channel fetchers (thin wrappers around existing modules) ─────


async def _fetch_reddit(topic: str, **kwargs: Any) -> list[Finding]:
    """Reddit findings: the Reddit API while it is usable, and while it is
    retired the threads a site-limited web search cites (TR-029)."""
    if reddit_search.retired():
        if not reddit_web.configured():
            raise reddit_search.RedditRetired()
        return await _fetch_reddit_web(topic, **kwargs)

    subreddits = kwargs.get("subreddits") or tenant_profile.default_subreddits()
    posts = await search_subreddits(
        topic,
        subreddits,
        since=kwargs.get("since", "30d"),
        limit_per_sub=kwargs.get("limit", 10),
    )
    return [
        Finding(
            source="reddit",
            channel="discourse",
            title=p.title,
            url=p.url,
            relevance=0.5,
            summary=(p.snippet or "")[:300],
            metadata={"score": getattr(p, "score", 0)},
        )
        for p in posts
    ]


# A web-search thread this young ranks a notch above older ones: the
# year-based recency bonus alone treats a 3-day and a 2-year thread alike.
RECENT_THREAD_DAYS = 30


async def _fetch_reddit_web(topic: str, **kwargs: Any) -> list[Finding]:
    """Reddit threads a site-limited web search cites for `topic`.

    All of Reddit unless the request names `subreddits`: research topics
    reach past the profile's subreddits, and the search finds topical ones
    (r/sqlite for a sqlite question) that a fixed list would miss.

    `since` drops nothing here. The search ranks by relevance, not time,
    and most of what it cites is old: probed 2026-12-15, 2 of 29 threads
    across three topics were under 30 days, so the default 30-day window
    would empty the channel. Each thread is kept and labelled with its age
    instead (`age_days_estimated`), estimated from its id against the
    pulse's stored mark (`reddit_mark`, the raw `reddit_web.NEWEST_MARK`
    value) or the seed; the estimate leans slow, so ages err young. No
    mark is written here. `limit` is the total, held
    to what one search returns (MAX_SITE_RESULTS). Engagement is unknown,
    so no score is given; a thread under RECENT_THREAD_DAYS ranks a notch
    higher, and `year` feeds the recency bonus.
    """
    now = reddit_web.utcnow()
    mark = reddit_web.load_mark(kwargs.get("reddit_mark"))
    limit = max(1, min(int(kwargs.get("limit", 10)), llm.MAX_SITE_RESULTS))
    result = await reddit_web.search(
        topic,
        kwargs.get("subreddits") or [],
        limit,
        tier_name=llm.RESEARCH_SEARCH_TIER,
    )
    top = reddit_web.ceiling(mark, now)
    findings = []
    for p in result.posts:
        # An id above the ceiling is not a real post yet.
        if reddit_web.id_value(p.id) > top:
            continue
        age = max(0.0, reddit_web.days_below_estimate(p.id, mark, now))
        findings.append(
            Finding(
                source="reddit-web",
                channel="discourse",
                title=p.title,
                url=p.url,
                relevance=0.55 if age <= RECENT_THREAD_DAYS else 0.5,
                summary=(p.snippet or "")[:300],
                metadata={
                    "subreddit": p.subreddit,
                    "engagement_known": False,
                    "age_days_estimated": round(age, 1),
                    "year": (now - timedelta(days=age)).year,
                },
            )
        )
    return findings


async def _fetch_github(topic: str, **kwargs: Any) -> list[Finding]:
    """Wrap github_search.search_repos and emit Findings."""

    repos = await search_repos(
        topic,
        min_stars=kwargs.get("min_stars", 50),
        language=kwargs.get("language"),
        limit=kwargs.get("limit", 10),
    )
    return [
        Finding(
            source="github",
            channel="code",
            title=r.full_name,
            url=r.url,
            relevance=0.5,
            summary=r.description or "",
            metadata={"stars": r.stars},
        )
        for r in repos
    ]


_ARXIV_API = "https://export.arxiv.org/api/query"
_S2_API = "https://api.semanticscholar.org/graph/v1/paper/search"
_ACADEMIC_TIMEOUT_S = 10.0  # per request, arXiv and Semantic Scholar


async def _search_arxiv(topic: str, limit: int) -> list[Finding]:
    """Papers arXiv (Atom) finds for `topic`; UpstreamError when it fails."""
    try:
        async with httpx.AsyncClient(timeout=_ACADEMIC_TIMEOUT_S) as client:
            resp = await client.get(
                _ARXIV_API,
                params={
                    "search_query": f"all:{topic}",
                    "start": 0,
                    "max_results": limit,
                    # arXiv ORs the words of a topic, so the newest
                    # matches are papers that share any one of them.
                    "sortBy": "relevance",
                    "sortOrder": "descending",
                },
            )
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
    except Exception as exc:
        logger.warning("academic.arxiv failed: %s", describe(exc))
        raise UpstreamError(f"arxiv: {describe(exc)}") from exc

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    out: list[Finding] = []
    for entry in root.findall("atom:entry", ns):
        title_el = entry.find("atom:title", ns)
        summary_el = entry.find("atom:summary", ns)
        id_el = entry.find("atom:id", ns)
        published_el = entry.find("atom:published", ns)
        if title_el is None or id_el is None:
            continue
        title = (title_el.text or "").strip()
        url = (id_el.text or "").strip()
        summary = (summary_el.text or "").strip() if summary_el is not None else ""
        year: int | None = None
        if published_el is not None and published_el.text:
            try:
                year = int(published_el.text[:4])
            except ValueError:
                year = None
        out.append(
            Finding(
                source="arxiv",
                channel="academic",
                title=title,
                url=url,
                relevance=0.55,
                summary=summary[:600],
                metadata={"year": year} if year else {},
            )
        )
    return out


async def _search_semantic_scholar(topic: str, limit: int) -> list[Finding]:
    """Papers Semantic Scholar (JSON) finds; UpstreamError when it fails."""
    try:
        async with httpx.AsyncClient(timeout=_ACADEMIC_TIMEOUT_S) as client:
            resp = await client.get(
                _S2_API,
                params={
                    "query": topic,
                    "limit": limit,
                    "fields": "title,abstract,url,year,citationCount,authors",
                },
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        logger.warning("academic.s2 failed: %s", describe(exc))
        raise UpstreamError(f"semantic_scholar: {describe(exc)}") from exc

    out: list[Finding] = []
    for item in data.get("data", []):
        title = item.get("title") or ""
        url = item.get("url") or ""
        if not title or not url:
            continue
        year = item.get("year")
        citations = item.get("citationCount") or 0
        out.append(
            Finding(
                source="semantic_scholar",
                channel="academic",
                title=title,
                url=url,
                relevance=0.55,
                summary=(item.get("abstract") or "")[:600],
                metadata={"year": year, "citations": citations},
            )
        )
    return out


async def _fetch_academic(topic: str, **kwargs: Any) -> list[Finding]:
    """Query arXiv (Atom) and Semantic Scholar (JSON) in parallel.

    Both endpoints are public/no-key. When one source fails its reason is
    appended to the ``partial`` list (if given) and the other's findings are
    returned; UpstreamError is raised only when both failed, so the
    orchestrator reports the channel as an error.
    """

    limit = int(kwargs.get("limit", 5))

    results = await asyncio.gather(
        _search_arxiv(topic, limit),
        _search_semantic_scholar(topic, limit),
        return_exceptions=True,
    )
    flat: list[Finding] = []
    failures: list[str] = []
    for r in results:
        if isinstance(r, BaseException):
            if not isinstance(r, Exception):
                raise r  # cancellation and the like are not source failures
            failures.append(str(r))
            continue
        flat.extend(r)
    if len(failures) == len(results):
        raise UpstreamError("; ".join(failures))
    partial = kwargs.get("partial")
    if partial is not None:
        partial.extend(failures)
    return flat


# Prose kept of a web-search answer; the links it cites come on top.
_SUMMARY_CHARS = 1500


_LINK = re.compile(r"https?://[^\s<>\"\[\]`]+")


def links_in(text: str) -> list[str]:
    """The distinct http(s) links in plain or Markdown text, in order."""
    links: dict[str, None] = {}
    for url in _LINK.findall(text):
        url = url.rstrip(".,;:!?*_'")
        # The ")" of a Markdown link, not one that belongs to the URL.
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1].rstrip(".,;:!?*_'")
        links[url] = None
    return list(links)


def _summary(text: str) -> str:
    """A web-search answer cut to size without losing a source.

    The proxy appends the cited pages after the prose, so a plain cut drops
    exactly those: every link past the cut is listed at the end instead.
    """
    if len(text) <= _SUMMARY_CHARS:
        return text
    # At a space, so no link is cut in half.
    head = text[: text.rfind(" ", 0, _SUMMARY_CHARS) + 1 or _SUMMARY_CHARS].rstrip()
    kept = set(links_in(head))
    lost = [url for url in links_in(text) if url not in kept]
    if not lost:
        return f"{head}..."
    return f"{head}...\n\nSources:\n" + "\n".join(f"- {url}" for url in lost)


async def _fetch_triz(topic: str, **kwargs: Any) -> list[Finding]:
    """Cross-domain analogical reasoning channel.

    Asks the proxy's web-search tier (OpenRouter `:online`) to find
    solutions in adjacent fields (queueing theory, biology, economics,
    control systems, etc.) that map onto the topic's contradiction.
    Returns one synthesized finding; the prompt steers the model toward
    concrete analogies with a domain-bridge mapping.
    """

    prompt = (
        f"TRIZ-style cross-domain analysis for: {topic}\n\n"
        "Find 3 solutions from adjacent domains (queueing theory, "
        "biology, control systems, economics, manufacturing, "
        "distributed systems). For each, name the domain, state the "
        "analogy in one sentence, and explain the bridge mapping in "
        "one sentence. Be specific."
    )
    text = await llm._llm_call(prompt, max_tokens=600, web_search=True)
    if not text:
        reason = llm.describe_last_failure() or "web search tier returned nothing"
        raise UpstreamError(f"triz: {reason}")
    return [
        Finding(
            source="triz",
            channel="triz",
            title=f"TRIZ analogies: {topic}"[:200],
            url="",
            relevance=0.45,
            summary=_summary(text),
            metadata={"raw_response_chars": len(text)},
        )
    ]


async def _fetch_web(topic: str, **kwargs: Any) -> list[Finding]:
    """Use the proxy's web-search tier (OpenRouter `:online`) for general
    discourse coverage.

    Returns one synthesized Finding per call; the reply is already a
    synthesis. The caller should treat this as a summary, not a list
    of pages.
    """

    prompt = (
        f"Web research request: {topic}\n\n"
        "Return a tight summary with the top 3 sources. For each, "
        "include the URL."
    )
    text = await llm._llm_call(prompt, max_tokens=800, web_search=True)
    if not text:
        reason = llm.describe_last_failure() or "web search tier returned nothing"
        raise UpstreamError(f"web: {reason}")
    return [
        Finding(
            source="web",
            channel="discourse",
            title=f"Web summary: {topic}"[:200],
            url="",
            relevance=0.4,
            summary=_summary(text),
            metadata={"raw_response_chars": len(text)},
        )
    ]


# ─── Orchestration ───────────────────────────────────────────────


DEFAULT_CHANNELS = ("discourse", "code", "discourse_web")

# Channels a request may name ('web' is shorthand for 'discourse_web').
# Typed so FastAPI rejects a typo with 422 instead of silently dropping it.
ResearchChannel = Literal[
    "discourse", "code", "discourse_web", "web", "academic", "triz"
]

# Channel-to-fetcher-name lookup. Resolved dynamically at call time
# via module globals so monkeypatch can swap fetchers in tests.
_CHANNEL_FETCHER_NAMES = {
    "discourse": "_fetch_reddit",
    "code": "_fetch_github",
    "discourse_web": "_fetch_web",
    "academic": "_fetch_academic",
    "triz": "_fetch_triz",
}


def _default_channels() -> list[str]:
    return [
        c
        for c in DEFAULT_CHANNELS
        # A retired Reddit with no web search is left out of the default
        # fan-out, not reported as a failed channel on every request.
        if not (
            c == "discourse" and reddit_search.retired() and not reddit_web.configured()
        )
    ]


def _settle_channels(
    used_channels: list[str],
    partials: list[list[str]],
    raw: Sequence[list[Finding] | BaseException],
) -> tuple[list[list[Finding]], dict[str, str]]:
    """Sort the gathered results into findings and errors, both by channel.

    Raises UpstreamError when every channel failed.
    """
    errors: dict[str, str] = {}
    channel_findings: list[list[Finding]] = []
    failed = 0
    for ch, partial, result in zip(used_channels, partials, raw):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result  # cancellation is not a channel failure
            errors[ch] = str(result) or type(result).__name__
            failed += 1
            channel_findings.append([])
            continue
        if partial:
            errors[ch] = "partial: " + "; ".join(partial)
        channel_findings.append(result)

    if used_channels and failed == len(used_channels):
        detail = "; ".join(f"{ch}: {msg}" for ch, msg in errors.items())
        raise UpstreamError(f"every research channel failed ({detail})")
    return channel_findings, errors


async def orchestrate_research(
    topic: str,
    channels: Sequence[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run a multi-source research session and return ranked findings.

    Channels (default: discourse, code, discourse_web):
    - 'discourse'      -> Reddit subreddits via `_fetch_reddit` (web search
      while Reddit is retired)
    - 'code'           -> GitHub repos via `_fetch_github`
    - 'discourse_web'  -> web search summary (OpenRouter `:online`) via
      `_fetch_web` (also accepted as the shorthand 'web')
    - 'academic'       -> arXiv and Semantic Scholar via `_fetch_academic`
    - 'triz'           -> cross-domain analogies via `_fetch_triz`

    Returns:
        {
          "topic": str,
          "channels": list[str],
          "findings": list[dict],   # ranked, with confidence flags
          "errors": dict[str, str], # channel -> error message
          "total": int,
        }

    A failed channel lands in ``errors`` and the rest still report. So does
    a channel that lost one of its sources, as ``partial: <source>: ...``,
    with the findings it did get.
    Raises UpstreamError when every requested channel failed, so a full
    outage never reads as "no findings".
    """
    if not topic or not topic.strip():
        raise ValueError("topic is required")

    selected = channels or _default_channels()
    # Each once: a channel named twice would be searched, and paid for, twice.
    selected = list(
        dict.fromkeys("discourse_web" if c == "web" else c for c in selected)
    )

    mod = sys.modules[__name__]

    fetchers = []
    used_channels: list[str] = []
    partials: list[list[str]] = []
    for ch in selected:
        fname = _CHANNEL_FETCHER_NAMES.get(ch)
        if fname is None:
            logger.warning("research: skipping unknown channel %s", ch)
            continue
        fn = getattr(mod, fname)
        partial: list[str] = []
        fetchers.append(fn(topic, **{**kwargs, "partial": partial}))
        partials.append(partial)
        used_channels.append(ch)

    raw = await asyncio.gather(*fetchers, return_exceptions=True)

    channel_findings, errors = _settle_channels(used_channels, partials, raw)
    merged = merge_findings(channel_findings)
    ranked = rank_findings(merged)
    flagged = flag_confidence(ranked)

    return {
        "topic": topic,
        "channels": used_channels,
        "findings": flagged,
        "errors": errors,
        "total": len(flagged),
    }
