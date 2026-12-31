"""Research findings filed as GitHub issues (TR-035): the gate, the text that
goes public, and the scheduled run."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

import github_issues
import issue_ideas
import tenant_profile
from errors import UpstreamError
from generators import GENERATORS, issue_jobs

PAPER = "https://arxiv.org/abs/2610.18522"
EVIDENCE = f"Recall fell from 73.6% to 27.4% ([paper]({PAPER})).\nhttps://github.com/a/b/issues/4"
CFG = issue_ideas.IssueConfig(projects=("skrills",))


def _verdict(**over) -> dict:
    return {
        "duplicate": False,
        "fit": 9,
        "actionable": 8,
        "evidence": 8,
        "title": "Cap how many skills load per session",
        "finding": "Relevant skills are missed when many are installed.",
        "proposal": "Let a sync target carry a per-session subset.",
        "steps": ["Measure recall at 50 and 500 skills", "Add a limit option"],
        "sources": [PAPER],
        **over,
    }


# ─── The gate ────────────────────────────────────────────────────────


def test_a_strong_cited_finding_passes():
    assert issue_ideas.rejection(_verdict(), EVIDENCE, [], CFG) is None


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"duplicate": True}, "already tracked"),
        ({"fit": 6}, "fit 6"),
        ({"actionable": 3}, "actionable 3"),
        ({"evidence": 0}, "evidence 0"),
        ({"sources": []}, "no source"),
        ({"sources": ["https://made.up/x"]}, "no source"),
        ({"title": " "}, "no title"),
        ({"proposal": ""}, "no proposal"),
    ],
)
def test_a_weak_or_uncited_finding_is_refused(over, why):
    assert why in issue_ideas.rejection(_verdict(**over), EVIDENCE, [], CFG)


def test_relevance_has_the_higher_bar():
    """A relevant finding that still needs work is worth keeping for later."""
    verdict = _verdict(fit=7, actionable=5, evidence=5)
    assert issue_ideas.rejection(verdict, EVIDENCE, [], CFG) is None


def test_a_title_the_repo_already_has_is_refused():
    titles = ["cap how many skills load, per session!"]
    assert "already tracked" in issue_ideas.rejection(_verdict(), EVIDENCE, titles, CFG)


@pytest.mark.parametrize(
    "reply",
    [
        "no json here",
        "{broken",
        "[1]",
        json.dumps({"fit": 9}),
        json.dumps(_verdict(fit="high")),
        json.dumps(_verdict(fit=True)),
        json.dumps(_verdict(fit=99)),
        json.dumps(_verdict(duplicate="no")),
        json.dumps(_verdict(steps="one")),
        json.dumps(_verdict(title=None)),
    ],
)
def test_an_unusable_reply_is_an_error_not_a_verdict(reply):
    with pytest.raises(ValueError):
        issue_ideas.parse_verdict(reply)


def test_a_reply_in_a_code_fence_is_read():
    reply = f"Here you go:\n```json\n{json.dumps(_verdict())}\n```"
    assert issue_ideas.parse_verdict(reply)["fit"] == 9


# ─── What goes public ────────────────────────────────────────────────


def test_the_body_says_who_filed_it_and_lists_only_real_sources():
    body = issue_ideas.issue_body(
        _verdict(sources=[PAPER, "https://made.up/x"]), EVIDENCE, "t1"
    )
    assert "Filed automatically by ClawRange" in body
    assert f"<{PAPER}>" in body
    assert "made.up" not in body
    assert "- [ ] Add a limit option" in body
    assert issue_ideas.marker("t1") in body


def test_web_text_cannot_ping_link_or_embed():
    """Findings quote web pages; none of it may notify people, link another
    repo's issue, close anything or load an image."""
    hostile = (
        "Thanks @octocat, fixes #12 and a/b#3 GH-7 ![x](https://evil/x.png) "
        "<img src=y> [click](https://evil/) `code` see https://evil/z\n# Heading"
    )
    body = issue_ideas.issue_body(
        _verdict(finding=hostile, proposal=hostile, steps=[hostile]), EVIDENCE, "t1"
    )
    assert "evil" not in body
    assert "#12" not in body and "#3" not in body and "GH-7" not in body
    assert "`@octocat`" in body
    assert "<img" not in body and "![" not in body and "](" not in body
    assert "\n# Heading" not in body
    title = issue_ideas.issue_title(_verdict(title=hostile))
    assert "@" not in title and "#1" not in title and "http" not in title
    assert len(title) <= issue_ideas.TITLE_CHARS


def test_a_github_source_is_not_a_live_link():
    """A link to someone's issue would add a mention to their timeline."""
    url = "https://github.com/a/b/issues/4"
    body = issue_ideas.issue_body(_verdict(sources=[url]), EVIDENCE, "t1")
    assert f"`{url}`" in body and f"<{url}>" not in body


def test_the_prompt_keeps_the_end_of_long_evidence():
    """The merged report is the last thing a research session writes."""
    text = "chatter " * 10_000 + "RANKED GAPS"
    prompt = issue_ideas.judge_prompt("skrills", "o/skrills", "", "", ["Old one"], text)
    assert "RANKED GAPS" in prompt and "Old one" in prompt
    assert len(prompt) < 30_000


# ─── Profile block ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "block",
    [
        "yes",
        {"projects": []},
        {"projects": ["typo"]},
        {"projects": ["skrills"], "min_score": 11},
        {"projects": ["skrills"], "min_score": True},
        {"projects": ["skrills"], "min_fit": 0},
        {"projects": ["skrills"], "max_per_week": 0},
        {"projects": ["skrills"], "label": ""},
        {"projects": ["skrills"], "surprise": 1},
    ],
)
def test_a_bad_block_fails_at_load(block):
    with pytest.raises(ValueError):
        issue_ideas.parse_config(block, {"skrills"})


def test_no_block_means_off():
    assert issue_ideas.parse_config(None, {"skrills"}) is None


def test_the_marketing_profile_files_for_code_repos_only():
    profile = tenant_profile.load_profile("marketing")
    cfg = issue_ideas.parse_config(
        profile.raw["repo_issues"], {p["slug"] for p in profile.projects}
    )
    assert "skrills" in cfg.projects
    assert "personal-brand" not in cfg.projects


# ─── The scheduled run ───────────────────────────────────────────────


class FakeRepo:
    """Stands in for github_issues: one repo's issues, in memory."""

    def __init__(self, monkeypatch):
        self.issues: list[github_issues.Issue] = []
        self.created: list[tuple[str, str, str]] = []
        self.fail_create: Exception | None = None
        self.fail_open: Exception | None = None
        self.replies: list[str | None] = []
        self.prompts: list[str] = []
        self.sent: list[str] = []
        monkeypatch.setattr(github_issues, "is_configured", lambda: True)
        monkeypatch.setattr(github_issues, "open_repo", self.open_repo)
        monkeypatch.setattr(github_issues, "create_issue", self.create_issue)
        monkeypatch.setattr(issue_jobs.llm, "_llm_call", self.llm)
        monkeypatch.setattr(issue_jobs.telegram, "notify", self.notify)
        profile = SimpleNamespace(
            name="t",
            projects=[{"slug": "skrills"}],
            raw={"repo_issues": {"projects": ["skrills"]}},
        )
        monkeypatch.setattr(
            issue_jobs.tenant_profile, "load_profile", lambda *a, **k: profile
        )
        self.profile = profile

    async def open_repo(self, owner, repo, label):
        if self.fail_open:
            raise self.fail_open
        return github_issues.Repo(owner, repo, "Sync skills", "# readme", self.issues)

    async def create_issue(self, repo, title, body, label):
        if self.fail_create:
            raise self.fail_create
        self.created.append((title, body, label))
        return self.add(title, body)

    def add(self, title, body="", days_old=0):
        issue = github_issues.Issue(
            number=len(self.issues) + 1,
            title=title,
            body=body,
            url=f"https://github.com/o/skrills/issues/{len(self.issues) + 1}",
            created_at=datetime.now(UTC) - timedelta(days=days_old),
        )
        self.issues.append(issue)
        return issue

    async def llm(self, prompt, max_tokens=100):
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else json.dumps(_verdict())

    async def notify(self, text):
        self.sent.append(text)
        return True


@pytest.fixture
def gh(monkeypatch):
    return FakeRepo(monkeypatch)


@pytest.fixture
def db(brain_db):
    brain_db.upsert_project("skrills", "o", "skrills", topics=["mcp"])
    brain_db.upsert_schedule("ri", "RI", "repo_issues", "17 10 * * *")
    return brain_db


def _research(db, desc="research:tome: skills", result=EVIDENCE, source="schedule"):
    task = db.create_task(desc, source=source)
    db.claim_task(task["id"])
    db.complete_task(task["id"], result, "completed")
    return task["id"]


async def _run(db) -> str:
    await GENERATORS["repo_issues"](db, schedule_id="ri")
    return db.get_schedule("ri")["last_status"]


@pytest.mark.asyncio
async def test_a_relevant_finding_becomes_one_issue(db, gh):
    task = _research(db)
    assert await _run(db) == "filed 1 issue (skrills #1)"
    [(title, body, label)] = gh.created
    assert title == "Cap how many skills load per session"
    assert issue_ideas.marker(task) in body
    assert label == "clawrange-idea"
    [message] = gh.sent
    assert "https://github.com/o/skrills/issues/1" in message
    # The same research is never judged or filed twice.
    assert (await _run(db)).startswith("skipped: no new research")
    assert len(gh.created) == 1 and len(gh.prompts) == 1


@pytest.mark.asyncio
async def test_a_weak_finding_is_judged_once_and_files_nothing(db, gh):
    _research(db)
    gh.replies = [json.dumps(_verdict(fit=2))]
    assert await _run(db) == "nothing filed: 1 finding below the bar"
    assert not gh.created and not gh.sent
    await _run(db)
    assert len(gh.prompts) == 1


@pytest.mark.asyncio
async def test_only_scheduled_research_is_considered(db, gh):
    """What the owner asked for in chat may be private; repos are public."""
    _research(db, source="user")
    _research(db, desc="Content idea for skrills: x")
    assert (await _run(db)).startswith("skipped: no new research")
    assert not gh.prompts


@pytest.mark.asyncio
async def test_the_weekly_cap_counts_what_is_on_github(db, gh):
    for n in range(2):
        gh.add(f"Idea {n}", issue_ideas.marker(f"old{n}"), days_old=n)
    _research(db)
    assert "weekly limit" in await _run(db)
    assert not gh.created and not gh.prompts
    # Not used up: it is judged once there is room again.
    gh.issues[0] = gh.issues[0]._replace(
        created_at=datetime.now(UTC) - timedelta(days=8)
    )
    assert (await _run(db)).startswith("filed 1 issue")


@pytest.mark.asyncio
async def test_no_llm_answer_leaves_the_finding_for_the_next_run(db, gh):
    _research(db)
    gh.replies = [None]
    assert (await _run(db)).startswith("error: skrills: no LLM answer")
    assert (await _run(db)).startswith("filed 1 issue")


@pytest.mark.asyncio
async def test_a_garbled_answer_leaves_the_finding_for_the_next_run(db, gh):
    _research(db)
    gh.replies = ["Sure!"]
    assert (await _run(db)).startswith("error: skrills:")
    assert (await _run(db)).startswith("filed 1 issue")


@pytest.mark.asyncio
async def test_a_create_that_timed_out_but_worked_is_not_repeated(db, gh):
    task = _research(db)
    gh.fail_create = UpstreamError("timed out")
    assert (await _run(db)).startswith("error: skrills: timed out")
    gh.fail_create = None
    gh.add("Cap how many", issue_ideas.marker(task))
    assert await _run(db) == "filed 1 issue (skrills #1)"
    assert not gh.created
    assert len(gh.sent) == 1


@pytest.mark.asyncio
async def test_a_repo_that_cannot_be_opened_is_an_error(db, gh):
    _research(db)
    gh.fail_open = UpstreamError("o/skrills: the token cannot push to it")
    assert "cannot push" in await _run(db)
    assert not gh.prompts


@pytest.mark.asyncio
async def test_no_token_and_no_block_are_named(db, gh, monkeypatch):
    _research(db)
    monkeypatch.setattr(github_issues, "is_configured", lambda: False)
    assert await _run(db) == "error: GITHUB_PAT is not set"
    gh.profile.raw = {}
    assert (await _run(db)).startswith("skipped: the profile has no repo_issues")


# ─── The GitHub calls ────────────────────────────────────────────────


class Rest:
    """The few githubkit calls github_issues makes."""

    def __init__(self, **repo):
        self.repo = {
            "name": "skrills",
            "owner": SimpleNamespace(login="o"),
            "description": "d",
            "archived": False,
            "has_issues": True,
            "permissions": SimpleNamespace(push=True),
            **repo,
        }
        self.posted: list[dict] = []
        self.rest = SimpleNamespace(
            repos=SimpleNamespace(async_get=self._get, async_get_readme=self._readme),
            issues=SimpleNamespace(
                async_list_for_repo=self._list, async_create=self._create
            ),
        )

    async def _get(self, **kw):
        return SimpleNamespace(parsed_data=SimpleNamespace(**self.repo))

    async def _readme(self, **kw):
        raise RuntimeError("404")

    async def _list(self, **kw):
        pull = SimpleNamespace(number=1, title="A PR", pull_request=object())
        issue = _raw_issue(2, "An issue")
        return SimpleNamespace(parsed_data=[issue] if "labels" in kw else [pull, issue])

    async def _create(self, **kw):
        self.posted.append(kw)
        return SimpleNamespace(parsed_data=_raw_issue(3, kw["title"]))


def _raw_issue(number, title):
    return SimpleNamespace(
        number=number,
        title=title,
        body=None,
        html_url=f"https://github.com/o/skrills/issues/{number}",
        created_at=datetime.now(UTC),
        pull_request=None,
    )


@pytest.mark.asyncio
async def test_open_repo_reads_issues_and_not_pull_requests(monkeypatch):
    monkeypatch.setattr(github_issues, "_client", lambda: Rest())
    repo = await github_issues.open_repo("old", "name", "clawrange-idea")
    # The answer's own name: a renamed repo is written to where it lives now.
    assert (repo.owner, repo.name) == ("o", "skrills")
    assert [i.number for i in repo.issues] == [2]
    assert repo.readme == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"archived": True}, "archived"),
        ({"has_issues": False}, "issues are off"),
        ({"permissions": SimpleNamespace(push=False)}, "cannot push"),
        ({"permissions": None}, "cannot push"),
    ],
)
async def test_a_repo_that_is_not_yours_to_file_in_is_refused(monkeypatch, over, why):
    monkeypatch.setattr(github_issues, "_client", lambda: Rest(**over))
    with pytest.raises(UpstreamError, match=why):
        await github_issues.open_repo("o", "skrills", "l")


@pytest.mark.asyncio
async def test_create_issue_posts_once_with_the_label(monkeypatch):
    client = Rest()
    monkeypatch.setattr(github_issues, "_client", lambda: client)
    repo = github_issues.Repo("o", "skrills", "", "", [])
    issue = await github_issues.create_issue(repo, "T", "B", "clawrange-idea")
    assert issue.number == 3
    [posted] = client.posted
    assert posted["labels"] == ["clawrange-idea"]


def test_the_writing_client_never_retries(monkeypatch):
    """A retried POST can file the same issue twice."""
    monkeypatch.setattr(github_issues, "GITHUB_PAT", "x")
    assert github_issues._client().config.auto_retry is None
