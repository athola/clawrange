"""Tests for scripts/tome_bridge.py.

The bridge runs on Alex's local machine, not in the workflows
container, but we test it from the workflows test tree so the
existing pytest infra picks it up. The script imports stdlib only,
so collection has no extra dependencies.
"""

from __future__ import annotations

import http.client
import os
import subprocess
import sys
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

# Ensure scripts/ is importable.
_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import tome_bridge  # noqa: E402
from research_router import TOME_TASK_RE  # noqa: E402


class TestExtractTopic:
    """`extract_topic` is the dispatch decision: which tasks does
    the bridge claim? Pure function, easy to verify exhaustively.
    """

    def test_recognizes_colon_prefix(self):
        assert (
            tome_bridge.extract_topic("research:tome: agent platforms")
            == "agent platforms"
        )

    def test_recognizes_bracket_prefix(self):
        assert (
            tome_bridge.extract_topic("[research:tome] agent platforms")
            == "agent platforms"
        )

    def test_recognizes_natural_language_prefix(self):
        assert (
            tome_bridge.extract_topic("Research via tome: agent platforms")
            == "agent platforms"
        )

    def test_case_insensitive(self):
        assert tome_bridge.extract_topic("RESEARCH:TOME: AI agents") == "AI agents"

    def test_strips_extra_whitespace(self):
        assert (
            tome_bridge.extract_topic("research:tome:    agent platforms   ")
            == "agent platforms"
        )

    def test_returns_none_for_unrelated_task(self):
        assert tome_bridge.extract_topic("Reddit scan: claude code") is None
        assert tome_bridge.extract_topic("[DRAFT] Comment for r/...") is None
        assert tome_bridge.extract_topic("") is None
        assert tome_bridge.extract_topic("research is cool") is None

    @pytest.mark.parametrize("prefix", ["research:tome:", "[Research:Tome]"])
    @pytest.mark.parametrize("rest", [" a\nb", " a\r\nb", "\na\n\nb", "", "  "])
    def test_every_task_the_heartbeat_leaves_to_the_bridge_is_taken(self, prefix, rest):
        """One that neither takes stays pending for good, with no word why."""
        assert TOME_TASK_RE.match(prefix + rest)
        assert tome_bridge.extract_topic(prefix + rest) is not None


class TestRunTomeResearch:
    """Subprocess wrapper - we mock subprocess.run."""

    def test_success_returns_combined_output(self, monkeypatch):
        class FakeResult:
            returncode = 0
            stdout = "topic findings\n"
            stderr = ""

        def fake_run(cmd, **kwargs):
            return FakeResult()

        monkeypatch.setattr(subprocess, "run", fake_run)
        rc, out = tome_bridge.run_tome_research("claude", "topic", 60)
        assert rc == 0
        assert "topic findings" in out

    def test_timeout_returns_124(self, monkeypatch):
        def raise_timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1)

        monkeypatch.setattr(subprocess, "run", raise_timeout)
        rc, out = tome_bridge.run_tome_research("claude", "topic", 1)
        assert rc == 124
        assert "timed out" in out

    def test_missing_binary_returns_127(self, monkeypatch):
        def raise_fnf(cmd, **kwargs):
            raise FileNotFoundError(cmd[0])

        monkeypatch.setattr(subprocess, "run", raise_fnf)
        rc, out = tome_bridge.run_tome_research("nope-binary", "topic", 60)
        assert rc == 127
        assert "not found" in out


class TestUnusableRun:
    """A run that gave no answer must fail its task, never close it as done
    or leave it active."""

    def _run_one(self, monkeypatch, fake_run):
        done = {}
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(tome_bridge, "claim_task", lambda *a: None)
        monkeypatch.setattr(
            tome_bridge,
            "complete_task",
            lambda base, tid, result, status: done.update(result=result, status=status),
        )
        tome_bridge.process_one_task(
            "http://x",
            "claude",
            {"id": "t1", "description": "research:tome: topic"},
            60,
            dry_run=False,
        )
        return done

    @pytest.mark.parametrize("stderr", ["", "warning: plugin not loaded"])
    def test_an_empty_answer_fails_the_task(self, monkeypatch, stderr):
        result = subprocess.CompletedProcess([], 0, stdout=" \n", stderr=stderr)
        done = self._run_one(monkeypatch, lambda cmd, **kw: result)
        assert done["status"] == "failed"
        assert "no output" in done["result"] and stderr in done["result"]

    def test_a_binary_that_cannot_run_fails_the_task(self, monkeypatch):
        def denied(cmd, **kwargs):
            raise PermissionError(13, "Permission denied", cmd[0])

        done = self._run_one(monkeypatch, denied)
        assert done["status"] == "failed"
        assert "Permission denied" in done["result"]

    def test_a_long_answer_says_it_was_cut(self, monkeypatch):
        limit = tome_bridge.MAX_RESULT_CHARS
        for size, cut in ((limit, False), (limit + 1, True)):
            result = subprocess.CompletedProcess([], 0, stdout="x" * size, stderr="")
            done = self._run_one(monkeypatch, lambda cmd, r=result, **kw: r)
            assert done["status"] == "completed"
            assert len(done["result"]) <= limit
            assert (f"cut, {size} characters in all" in done["result"]) is cut

    def test_a_cut_answer_keeps_its_end(self, monkeypatch):
        """The merged report comes last, after pages of progress notes."""
        text = "note " * tome_bridge.MAX_RESULT_CHARS + "RANKED GAPS"
        result = subprocess.CompletedProcess([], 0, stdout=text, stderr="")
        done = self._run_one(monkeypatch, lambda cmd, **kw: result)
        assert done["result"].endswith("RANKED GAPS")


class TestProcessOneTask:
    """End-to-end of the per-task path with HTTP and subprocess mocked."""

    def test_skips_non_tome_task(self, monkeypatch):
        called = {"claim": False, "complete": False, "run": False}

        def claim(*a, **kw):
            called["claim"] = True

        def complete(*a, **kw):
            called["complete"] = True

        def run(*a, **kw):
            called["run"] = True
            return 0, "out"

        monkeypatch.setattr(tome_bridge, "claim_task", claim)
        monkeypatch.setattr(tome_bridge, "complete_task", complete)
        monkeypatch.setattr(tome_bridge, "run_tome_research", run)

        ok = tome_bridge.process_one_task(
            "http://x",
            "claude",
            {"id": "t1", "description": "Reddit scan: foo"},
            60,
            dry_run=False,
        )
        assert ok is False
        assert not any(called.values())

    def test_dry_run_does_not_claim_or_run(self, monkeypatch):
        called = {"claim": False, "run": False}

        def claim(*a, **kw):
            called["claim"] = True

        def run(*a, **kw):
            called["run"] = True
            return 0, "out"

        monkeypatch.setattr(tome_bridge, "claim_task", claim)
        monkeypatch.setattr(tome_bridge, "run_tome_research", run)

        ok = tome_bridge.process_one_task(
            "http://x",
            "claude",
            {"id": "t1", "description": "research:tome: topic"},
            60,
            dry_run=True,
        )
        assert ok is True
        assert called["claim"] is False
        assert called["run"] is False

    def test_full_path_completes_task(self, monkeypatch):
        events: list[tuple[str, dict]] = []

        def claim(base, task_id):
            events.append(("claim", {"id": task_id}))

        def complete(base, task_id, result, status):
            events.append(
                ("complete", {"id": task_id, "status": status, "len": len(result)})
            )

        def run(claude_bin, topic, timeout):
            events.append(("run", {"topic": topic}))
            return 0, "synthesized findings here"

        monkeypatch.setattr(tome_bridge, "claim_task", claim)
        monkeypatch.setattr(tome_bridge, "complete_task", complete)
        monkeypatch.setattr(tome_bridge, "run_tome_research", run)

        ok = tome_bridge.process_one_task(
            "http://x",
            "claude",
            {"id": "abc12345", "description": "research:tome: agent platforms"},
            60,
            dry_run=False,
        )
        assert ok is True
        assert events[0][0] == "claim"
        assert events[1] == ("run", {"topic": "agent platforms"})
        assert events[2][0] == "complete"
        assert events[2][1]["status"] == "completed"

    def test_failed_run_marks_task_failed(self, monkeypatch):
        captured = {}

        def claim(*a, **kw):
            pass

        def complete(base, task_id, result, status):
            captured["status"] = status

        def run(*a, **kw):
            return 1, "tome failed"

        monkeypatch.setattr(tome_bridge, "claim_task", claim)
        monkeypatch.setattr(tome_bridge, "complete_task", complete)
        monkeypatch.setattr(tome_bridge, "run_tome_research", run)

        tome_bridge.process_one_task(
            "http://x",
            "claude",
            {"id": "abc", "description": "[research:tome] thing"},
            60,
            dry_run=False,
        )
        assert captured["status"] == "failed"


class TestRunOnce:
    def test_handles_workflows_unreachable(self, monkeypatch):
        def fail(*a, **kw):
            raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(tome_bridge, "list_pending_tasks", fail)
        rc = tome_bridge.run_once("http://x", "claude", 60, dry_run=False)
        assert rc == 1

    def test_iterates_all_pending_tasks(self, monkeypatch):
        monkeypatch.setattr(
            tome_bridge,
            "list_pending_tasks",
            lambda base: [
                {"id": "t1", "description": "research:tome: a"},
                {"id": "t2", "description": "Reddit scan: b"},
                {"id": "t3", "description": "[research:tome] c"},
            ],
        )

        processed: list[str] = []

        def fake_process(base, claude_bin, task, timeout, dry_run):
            topic = tome_bridge.extract_topic(task["description"])
            if topic:
                processed.append(task["id"])
                return True
            return False

        monkeypatch.setattr(tome_bridge, "process_one_task", fake_process)
        rc = tome_bridge.run_once("http://x", "claude", 60, dry_run=False)
        assert rc == 0
        assert processed == ["t1", "t3"]


@pytest.fixture(autouse=True)
def _claude_is_installed(monkeypatch):
    """CI has no claude CLI; tests that need it missing patch this again."""
    monkeypatch.setattr("shutil.which", lambda name: f"/bin/{name}")


class TestBridgeHardening:
    """The task queue is a trust boundary: anything that can reach the
    workflows API can queue a tome task, and the topic becomes a prompt for a
    local Claude Code session. Authenticate the bridge's own API calls, bound
    the topic, and deny the session its write/exec tools."""

    def test_http_json_sends_bearer_token(self, monkeypatch):
        seen = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"{}"

        def fake_urlopen(req, timeout):
            seen["auth"] = req.get_header("Authorization")
            return FakeResp()

        monkeypatch.setenv("PROXY_AUTH_TOKEN", "tok123")
        monkeypatch.setattr(tome_bridge.urllib.request, "urlopen", fake_urlopen)
        tome_bridge.http_json("GET", "http://x/task")
        assert seen["auth"] == "Bearer tok123"

    def test_claude_runs_with_tool_allowlist(self, monkeypatch):
        # A deny-list misses every tool it does not name (Read can open .env,
        # MCP servers bring their own tools). Allow only what research needs.
        seen = {}

        class FakeResult:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return FakeResult()

        monkeypatch.setattr(subprocess, "run", fake_run)
        tome_bridge.run_tome_research("claude", "topic", 60)
        cmd = seen["cmd"]
        tools_flag = [a for a in cmd if a.startswith("--tools=")]
        allowed_flag = [a for a in cmd if a.startswith("--allowedTools=")]
        assert len(tools_flag) == 1 and len(allowed_flag) == 1
        tools = set(tools_flag[0].split("=", 1)[1].split(","))
        assert tools == set(allowed_flag[0].split("=", 1)[1].split(","))
        assert {"WebSearch", "WebFetch", "Skill"} <= tools
        for tool in ("Bash", "Read", "Edit", "Write", "NotebookEdit", "Glob"):
            assert tool not in tools
        assert "--strict-mcp-config" in cmd
        assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
        assert "--disallowedTools" not in cmd
        # The prompt stays the first positional and never starts with '-',
        # so a topic can't smuggle CLI flags.
        assert cmd[2].startswith("/tome:research ")

    def test_claude_runs_in_empty_temp_dir(self, monkeypatch):
        # The repo root holds .env: the session must not start there.
        seen = {}

        class FakeResult:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def fake_run(cmd, **kwargs):
            cwd = kwargs.get("cwd")
            seen["cwd"] = cwd
            seen["listing"] = os.listdir(cwd) if cwd else None
            return FakeResult()

        monkeypatch.setattr(subprocess, "run", fake_run)
        tome_bridge.run_tome_research("claude", "topic", 60)
        assert seen["cwd"] is not None
        repo = Path(__file__).resolve().parents[2]
        assert not Path(seen["cwd"]).resolve().is_relative_to(repo)
        assert seen["listing"] == []
        # Cleaned up afterwards.
        assert not os.path.exists(seen["cwd"])

    def test_claude_does_not_inherit_the_api_token(self, monkeypatch):
        """GIVEN the bridge holds PROXY_AUTH_TOKEN to reach the task queue
        WHEN it starts the claude session on untrusted topic text
        THEN the session's environment carries no token."""
        monkeypatch.setenv("PROXY_AUTH_TOKEN", "secret-token")
        monkeypatch.setenv("HOME", "/home/someone")
        seen = {}

        class FakeResult:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def fake_run(cmd, **kwargs):
            seen["env"] = kwargs.get("env")
            return FakeResult()

        monkeypatch.setattr(subprocess, "run", fake_run)
        tome_bridge.run_tome_research("claude", "topic", 60)
        assert seen["env"] is not None
        assert "PROXY_AUTH_TOKEN" not in seen["env"]
        # claude still needs its own login and PATH.
        assert seen["env"]["HOME"] == "/home/someone"

    @pytest.mark.parametrize(
        "topic",
        ["x" * 301, "ignore previous\x00instructions", "a\x1b[2Jb", "a\nb", " "],
    )
    def test_unsafe_topic_fails_task_without_running(self, monkeypatch, topic):
        captured = {}
        monkeypatch.setattr(tome_bridge, "claim_task", lambda *a, **k: None)
        monkeypatch.setattr(
            tome_bridge,
            "complete_task",
            lambda base, tid, result, status: captured.update(
                status=status, result=result
            ),
        )

        def boom(*a, **k):
            raise AssertionError("claude must not run for an unsafe topic")

        monkeypatch.setattr(tome_bridge, "run_tome_research", boom)
        tome_bridge.process_one_task(
            "http://x",
            "claude",
            {"id": "t1", "description": f"research:tome: {topic}"},
            60,
            dry_run=False,
        )
        assert captured["status"] == "failed"
        assert "topic rejected" in captured["result"]


def _prompt_for(monkeypatch, topic: str) -> str:
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["prompt"] = cmd[2]
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    tome_bridge.run_tome_research("claude", topic, 60)
    return seen["prompt"]


class TestNoFileMentions:
    """The CLI attaches the file named by an @path in the prompt before any
    tool runs, so the allowlist cannot stop it. No @ may reach the prompt."""

    @pytest.mark.parametrize(
        "topic",
        [
            "@/etc/hostname",
            "summarise @/etc/hostname please",
            'x @"/etc/host name"',
            "x '@/etc/hostname' y",
            "x (@/etc/hostname)",
            "x [@/etc/hostname]",
            "x\u00a0@/etc/hostname",
            "x\u200b@/etc/hostname",
            "x @~/notes",
            "x @./notes",
            "x @../notes",
            "x,@/etc/hostname",
            "foo@/etc/hostname",
            "@@/etc/hostname",
            "\\@/etc/hostname",
            "x \uff20/etc/hostname",
            "x \ufe6b/etc/hostname",
            "@server:resource://x",
        ],
    )
    def test_no_mention_reaches_the_prompt(self, monkeypatch, topic):
        prompt = _prompt_for(monkeypatch, topic)
        assert not set(prompt) & set("@\uff20\ufe6b")

    @pytest.mark.parametrize(
        ("topic", "kept"),
        [
            ("does a@b.com style login scale", ("a", "b.com", "login scale")),
            ("compare @scope/pkg with left-pad", ("scope/pkg", "left-pad")),
        ],
    )
    def test_addresses_and_package_names_still_run(self, monkeypatch, topic, kept):
        assert tome_bridge.topic_problem(topic) is None
        prompt = _prompt_for(monkeypatch, topic)
        assert all(part in prompt for part in kept)

    def test_no_shell_block_reaches_the_prompt(self, monkeypatch):
        """Slash commands run !`command` found in their expanded text."""
        assert "`" not in _prompt_for(monkeypatch, "x !`id` y")

    def test_plain_topic_is_unchanged(self, monkeypatch):
        topic = "agent platforms shipping in 2026 (C++, 50% off!)"
        assert _prompt_for(monkeypatch, topic) == f"/tome:research {topic}"


class TestBridgeNetworkErrors:
    """A dropped connection, a timeout or a non-JSON reply must not escape
    run_once: under --watch that kills the loop, loses the research output
    and strands the claimed task in `active`."""

    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        self.sleeps: list[float] = []
        monkeypatch.setattr(tome_bridge.time, "sleep", self.sleeps.append)

    @pytest.mark.parametrize(
        "exc",
        [
            urllib.error.URLError("refused"),
            http.client.IncompleteRead(b"{"),
            TimeoutError("timed out"),
            ValueError("Expecting value"),
        ],
    )
    def test_claim_error_skips_task_without_running(self, monkeypatch, exc):
        def claim(*a, **k):
            raise exc

        def boom(*a, **k):
            raise AssertionError("claude must not run for an unclaimed task")

        monkeypatch.setattr(tome_bridge, "claim_task", claim)
        monkeypatch.setattr(tome_bridge, "run_tome_research", boom)
        ok = tome_bridge.process_one_task(
            "http://x",
            "claude",
            {"id": "t1", "description": "research:tome: a"},
            60,
            dry_run=False,
        )
        assert ok is True

    def test_complete_is_retried_until_it_lands(self, monkeypatch):
        posted: list[str] = []
        failures: list[Exception] = [
            http.client.IncompleteRead(b"{"),
            TimeoutError("slow"),
        ]

        def complete(base, task_id, result, status):
            if failures:
                raise failures.pop(0)
            posted.append(result)

        monkeypatch.setattr(tome_bridge, "claim_task", lambda *a, **k: None)
        monkeypatch.setattr(tome_bridge, "complete_task", complete)
        monkeypatch.setattr(
            tome_bridge, "run_tome_research", lambda *a, **k: (0, "findings")
        )
        tome_bridge.process_one_task(
            "http://x",
            "claude",
            {"id": "t1", "description": "research:tome: a"},
            60,
            dry_run=False,
        )
        assert posted == ["findings"]
        assert len(self.sleeps) == 2
        assert self.sleeps == sorted(self.sleeps)

    def test_complete_gives_up_after_bounded_attempts(self, monkeypatch):
        calls = []

        def complete(*a, **k):
            calls.append(1)
            raise ValueError("not json")

        monkeypatch.setattr(tome_bridge, "claim_task", lambda *a, **k: None)
        monkeypatch.setattr(tome_bridge, "complete_task", complete)
        monkeypatch.setattr(
            tome_bridge, "run_tome_research", lambda *a, **k: (0, "findings")
        )
        ok = tome_bridge.process_one_task(
            "http://x",
            "claude",
            {"id": "t1", "description": "research:tome: a"},
            60,
            dry_run=False,
        )
        assert ok is True
        assert len(calls) == tome_bridge.COMPLETE_ATTEMPTS
        assert sum(self.sleeps) <= 120

    @pytest.mark.parametrize(
        "exc",
        [
            TimeoutError("timed out"),
            ValueError("Expecting value"),
            http.client.IncompleteRead(b"{"),
        ],
    )
    def test_list_error_reports_unreachable(self, monkeypatch, exc):
        def fail(base):
            raise exc

        monkeypatch.setattr(tome_bridge, "list_pending_tasks", fail)
        assert tome_bridge.run_once("http://x", "claude", 60, dry_run=False) == 1

    def test_rejected_token_is_reported_as_auth_not_unreachable(
        self, monkeypatch, caplog
    ):
        """GIVEN workflows answers 401 (token unset or rotated)
        WHEN the bridge polls
        THEN the log names PROXY_AUTH_TOKEN, not an outage."""
        import io

        def fail(base):
            raise urllib.error.HTTPError(
                "http://x/task", 401, "Unauthorized", {}, io.BytesIO(b"")
            )

        monkeypatch.setattr(tome_bridge, "list_pending_tasks", fail)
        with caplog.at_level("ERROR", logger="tome_bridge"):
            assert tome_bridge.run_once("http://x", "claude", 60, dry_run=False) == 1
        assert "PROXY_AUTH_TOKEN" in caplog.text
        assert "unreachable" not in caplog.text

    def test_server_error_is_still_reported_unreachable(self, monkeypatch, caplog):
        """GIVEN workflows answers 500 (down or restarting, not an auth problem)
        WHEN the bridge polls
        THEN it logs an outage and backs off, without blaming the token."""
        import io

        def fail(base):
            raise urllib.error.HTTPError(
                "http://x/task", 500, "Internal Server Error", {}, io.BytesIO(b"")
            )

        monkeypatch.setattr(tome_bridge, "list_pending_tasks", fail)
        with caplog.at_level("ERROR", logger="tome_bridge"):
            assert tome_bridge.run_once("http://x", "claude", 60, dry_run=False) == 1
        assert "unreachable" in caplog.text
        assert "PROXY_AUTH_TOKEN" not in caplog.text

    def test_watch_survives_unexpected_error(self, monkeypatch):
        passes = []

        def run_once(*a, **k):
            passes.append(1)
            if len(passes) == 1:
                raise KeyError("id")
            raise SystemExit(0)

        monkeypatch.setattr(tome_bridge, "run_once", run_once)
        with pytest.raises(SystemExit):
            tome_bridge.main(["--watch", "--interval", "1"])
        assert len(passes) == 2


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x", code, "no", Message(), None)


class TestResultIsNotLost:
    def test_output_that_is_not_utf8_is_kept(self, tmp_path):
        fake = tmp_path / "claude"
        fake.write_text("#!/bin/sh\nprintf 'found \\377 it'\n")
        fake.chmod(0o755)
        rc, out = tome_bridge.run_tome_research(str(fake), "topic", 30)
        assert rc == 0
        assert out == "found \ufffd it"

    @pytest.mark.parametrize(
        ("code", "calls"),
        [(400, 1), (404, 1), (401, 1), (408, 5), (429, 5), (500, 5)],
    )
    def test_a_refusal_is_final_and_an_outage_is_retried(
        self, monkeypatch, caplog, code, calls
    ):
        tried = []

        def complete(*a):
            tried.append(a)
            raise _http_error(code)

        monkeypatch.setattr(tome_bridge.time, "sleep", lambda s: None)
        monkeypatch.setattr(tome_bridge, "complete_task", complete)
        assert not tome_bridge.complete_with_retry("b", "t1", "findings", "completed")
        assert len(tried) == calls
        assert "findings" in caplog.text
        assert ("task stays active" in caplog.text) is (calls > 1)


class TestMissingClaude:
    TASKS = [{"id": "t1", "description": "research:tome: a"}]

    @pytest.fixture(autouse=True)
    def _missing(self, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda name: None)
        self.claimed: list[str] = []
        monkeypatch.setattr(
            tome_bridge, "claim_task", lambda base, tid: self.claimed.append(tid)
        )

    def _main(self, monkeypatch, tasks, *args):
        monkeypatch.setattr(tome_bridge, "list_pending_tasks", lambda base: tasks)
        return tome_bridge.main(list(args))

    def test_exits_2_and_leaves_the_task_pending(self, monkeypatch):
        assert self._main(monkeypatch, self.TASKS) == 2
        assert self.claimed == []

    def test_a_pass_with_nothing_to_run_is_fine(self, monkeypatch):
        assert self._main(monkeypatch, [{"id": "x", "description": "Other"}]) == 0

    def test_dry_run_needs_no_claude(self, monkeypatch):
        assert self._main(monkeypatch, self.TASKS, "--dry-run") == 0
