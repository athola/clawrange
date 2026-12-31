"""The only module that writes to GitHub: open one of the owner's repos and
file an issue in it (TR-035). Searching GitHub is `github_search`.
"""

from __future__ import annotations

import base64
import os
from datetime import datetime
from typing import Any, NamedTuple

from errors import UpstreamError, describe
from github_search import HTTP_TIMEOUT_S

GITHUB_PAT = os.getenv("GITHUB_PAT", "")
# Recent issues shown to the judge, open and closed.
_PAGE = 100


class Issue(NamedTuple):
    number: int
    title: str
    body: str
    url: str
    created_at: datetime


class Repo(NamedTuple):
    owner: str
    name: str
    description: str
    readme: str
    issues: list[Issue]


def is_configured() -> bool:
    return bool(GITHUB_PAT)


def _client() -> Any:
    from githubkit import GitHub

    # No retries: a repeated POST could file the same issue twice.
    return GitHub(
        GITHUB_PAT, timeout=HTTP_TIMEOUT_S, auto_retry=False, http_cache=False
    )


def _issue(raw: Any) -> Issue:
    return Issue(raw.number, raw.title, raw.body or "", raw.html_url, raw.created_at)


async def _readme(client: Any, owner: str, repo: str) -> str:
    """The README, or "" when there is none: it only helps the judge."""
    try:
        resp = await client.rest.repos.async_get_readme(owner=owner, repo=repo)
        return base64.b64decode(resp.parsed_data.content).decode("utf-8", "replace")
    except Exception:
        return ""


async def open_repo(owner: str, repo: str, label: str) -> Repo:
    """A repo the token may push to, with its recent issues and every recent
    one carrying `label`. Raises UpstreamError when it cannot be filed in."""
    client = _client()
    try:
        data = (await client.rest.repos.async_get(owner=owner, repo=repo)).parsed_data
        # Its current name: GitHub redirects a renamed repo's reads, not writes.
        owner, repo = data.owner.login, data.name
        where = f"{owner}/{repo}"
        if data.archived:
            raise UpstreamError(f"{where} is archived")
        if not data.has_issues:
            raise UpstreamError(f"{where}: issues are off")
        if not getattr(data.permissions, "push", False):
            raise UpstreamError(f"{where}: the token cannot push to it")
        found: dict[int, Issue] = {}
        for extra in ({}, {"labels": label}):
            resp = await client.rest.issues.async_list_for_repo(
                owner=owner, repo=repo, state="all", per_page=_PAGE, **extra
            )
            for raw in resp.parsed_data:
                if not raw.pull_request:
                    found[raw.number] = _issue(raw)
        readme = await _readme(client, owner, repo)
    except UpstreamError:
        raise
    except Exception as exc:
        raise UpstreamError(f"GitHub could not be read: {describe(exc)}") from exc
    return Repo(owner, repo, data.description or "", readme, list(found.values()))


async def create_issue(repo: Repo, title: str, body: str, label: str) -> Issue:
    """File one issue; GitHub creates the label if the repo lacks it."""
    try:
        resp = await _client().rest.issues.async_create(
            owner=repo.owner, repo=repo.name, title=title, body=body, labels=[label]
        )
        return _issue(resp.parsed_data)
    except Exception as exc:
        raise UpstreamError(f"the issue was not confirmed: {describe(exc)}") from exc
