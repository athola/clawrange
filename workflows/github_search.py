"""GitHub search adapter — githubkit async wrapper for marketing research.

Calls GitHub's Search API for repos and issues, and the Traffic API
for self-repo analytics. Search works keyless (at a lower rate limit), so
a missing PAT is not an error; a failed search raises ``UpstreamError``
so callers never mistake "could not look" for "nothing found".
"""

import base64
import logging
import os
import re
from datetime import UTC, datetime

from pydantic import BaseModel

from errors import UpstreamError, describe

logger = logging.getLogger("clawrange.github")


# ─── Configuration ──────────────────────────────────────────────────

GITHUB_PAT = os.getenv("GITHUB_PAT", "")

# githubkit waits forever by default, and a job that never ends blocks its
# own later runs.
HTTP_TIMEOUT_S = 20.0


async def is_configured() -> bool:
    return bool(GITHUB_PAT)


# ─── Models ──────────────────────────────────────────────────────────


class GitHubRepo(BaseModel):
    id: int
    full_name: str
    url: str
    description: str | None = None
    stars: int
    language: str | None = None
    topics: list[str] = []


class GitHubIssue(BaseModel):
    id: int
    number: int
    title: str
    url: str
    state: str
    repository: str
    labels: list[str] = []


class GitHubTrafficSnapshot(BaseModel):
    owner: str
    repo: str
    views_count: int
    views_uniques: int
    clones_count: int
    clones_uniques: int
    fetched_at: str


# ─── Client Factory ──────────────────────────────────────────────────


def _get_client():
    """Get a githubkit GitHub client (sync, uses httpx internally)."""
    try:
        from githubkit import GitHub
        from githubkit.retry import RETRY_SERVER_ERROR
    except ImportError:
        return None
    # By default githubkit also sleeps out a rate limit, up to an hour. Its
    # HTTP cache drops the timeout on the way to the network, so it is off.
    return GitHub(
        GITHUB_PAT or None,
        timeout=HTTP_TIMEOUT_S,
        auto_retry=RETRY_SERVER_ERROR,
        http_cache=False,
    )


def _require_client():
    """A client for search; keyless search works, so only a missing
    githubkit means GitHub cannot be searched at all."""
    client = _get_client()
    if not client:
        logger.warning("githubkit not installed; GitHub search unavailable")
        raise UpstreamError("GitHub search unavailable: githubkit not installed")
    return client


# ─── Search Functions ────────────────────────────────────────────────


async def search_repos(
    query: str,
    min_stars: int = 0,
    language: str | None = None,
    sort: str = "stars",
    limit: int = 25,
) -> list[GitHubRepo]:
    """Search GitHub repositories. Raises UpstreamError if the search failed."""
    client = _require_client()

    parts = [query]
    if min_stars > 0:
        parts.append(f"stars:>={min_stars}")
    if language:
        parts.append(f"language:{language}")
    full_query = " ".join(parts)

    try:
        resp = await client.rest.search.async_repos(
            q=full_query, sort=sort, order="desc", per_page=limit
        )
        return [
            GitHubRepo(
                id=item.id,
                full_name=item.full_name,
                url=item.html_url,
                description=item.description,
                stars=item.stargazers_count,
                language=item.language,
                topics=item.topics or [],
            )
            for item in resp.parsed_data.items
        ]
    except Exception as exc:
        logger.warning("GitHub repo search failed: %s", describe(exc))
        raise UpstreamError(f"GitHub repo search failed: {describe(exc)}") from exc


async def search_issues(
    query: str,
    limit: int = 25,
) -> list[GitHubIssue]:
    """Search GitHub issues and PRs. Raises UpstreamError if the search failed."""
    client = _require_client()

    try:
        resp = await client.rest.search.async_issues_and_pull_requests(
            q=query, sort="updated", order="desc", per_page=limit
        )
        return [
            GitHubIssue(
                id=item.id,
                number=item.number,
                title=item.title,
                url=item.html_url,
                state=item.state,
                # ".../repos/<owner>/<name>"
                repository="/".join(item.repository_url.split("/")[-2:]),
                labels=[lb.name for lb in (item.labels or [])],
            )
            for item in resp.parsed_data.items
        ]
    except Exception as exc:
        logger.warning("GitHub issue search failed: %s", describe(exc))
        raise UpstreamError(f"GitHub issue search failed: {describe(exc)}") from exc


async def get_self_traffic(owner: str, repo: str) -> GitHubTrafficSnapshot | None:
    """Get 14-day traffic stats for a repo. Requires PAT with repo scope."""
    client = _get_client()
    if not client or not GITHUB_PAT:
        logger.warning("GitHub PAT not configured — traffic unavailable")
        return None

    try:
        views_resp = await client.rest.repos.async_get_views(owner=owner, repo=repo)
        clones_resp = await client.rest.repos.async_get_clones(owner=owner, repo=repo)

        views_data = views_resp.parsed_data
        clones_data = clones_resp.parsed_data

        return GitHubTrafficSnapshot(
            owner=owner,
            repo=repo,
            views_count=views_data.count or 0,
            views_uniques=views_data.uniques or 0,
            clones_count=clones_data.count or 0,
            clones_uniques=clones_data.uniques or 0,
            fetched_at=datetime.now(UTC).isoformat(),
        )
    except Exception as exc:
        logger.warning(
            "GitHub traffic fetch failed for %s/%s: %s", owner, repo, describe(exc)
        )
        return None


def _lists_repo(readme: str, url: str) -> bool:
    """Whether `readme` links to exactly this repo.

    GitHub names ignore case, and `Foo` is not `Foo-Extra` or `Foo.js`.
    """
    pattern = rf"(?<![\w-]){re.escape(url)}(?:\.git)?(?![\w-]|\.\w)"
    return re.search(pattern, readme, re.IGNORECASE) is not None


async def check_awesome_list(
    list_owner: str, list_repo: str, target_urls: list[str]
) -> dict[str, bool] | None:
    """Check whether target URLs appear in an awesome-list README.

    Returns a dict mapping each target URL to whether it was found, or None
    when the README could not be read: "unknown" must never look like "not
    listed", or callers would queue false submission tasks.
    """
    client = _get_client()
    if not client:
        return None

    try:
        resp = await client.rest.repos.async_get_readme(
            owner=list_owner, repo=list_repo
        )

        readme = resp.parsed_data
        if not readme.content:
            # GitHub leaves the content empty for files over 1 MB.
            logger.warning("%s/%s README came without content", list_owner, list_repo)
            return None
        content = base64.b64decode(readme.content).decode()
        return {url: _lists_repo(content, url) for url in target_urls}
    except Exception as exc:
        logger.warning(
            "Failed to fetch %s/%s README: %s", list_owner, list_repo, describe(exc)
        )
        return None
