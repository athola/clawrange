"""The heartbeat: tasks it picks, works and settles, and what it asks a model."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

import digest
import heartbeat
import llm
import research_router
import telegram
from tests.helpers import (
    AUTH_HEADER,
    CRON_TAGGED_HEARTBEAT,
    FAKE_ENV,
    HEARTBEAT_BODY,
    mock_response,
    reset_state,
)


@pytest.mark.usefixtures("marketing_persona")
class TestPersonaBackstoryStripping:
    """When tasks route to the OpenRouter `:online` search tier, Exa runs
    web search on the full prompt. The Halo character backstory in soul.md
    pollutes that search with Halopedia / Master Chief citations. Tasks
    routed to the search tier must get a soul.md with the backstory
    sections stripped — operational sections (Marketing Mode, Research
    Mode, What You Can Do) stay so the model still understands its job."""

    def test_strips_who_you_are_section(self):
        from heartbeat import _strip_persona_backstory

        soul = (
            "You are John-117, Alex's executive assistant.\n\n"
            "## Who You Are\n"
            "- Master Chief Petty Officer John-117 — Spartan-II super-soldier\n"
            "- Born John in 2511 on Eridanus II\n\n"
            "## What You Can Do\n"
            "- Manage the task queue\n"
        )
        stripped = _strip_persona_backstory(soul)
        assert "Spartan-II" not in stripped
        assert "Master Chief Petty Officer" not in stripped
        assert "Eridanus II" not in stripped
        # Operational section preserved
        assert "Manage the task queue" in stripped

    def test_strips_your_character_section(self):
        from heartbeat import _strip_persona_backstory

        soul = (
            "## Your Character\n"
            "- Leader of Blue Team, feared by the Covenant as 'The Demon'\n"
            "- Wears MJOLNIR Powered Assault Armor, partnered with Cortana\n\n"
            "## Marketing Mode\n"
            "- Lurk and comment first\n"
        )
        stripped = _strip_persona_backstory(soul)
        assert "MJOLNIR" not in stripped
        assert "Cortana" not in stripped
        assert "Covenant" not in stripped
        # Operational section preserved
        assert "Lurk and comment first" in stripped

    def test_preserves_inline_johh_117_reference_in_operational_text(self):
        """The backstory blocks are the search-pollution source. Stray
        mentions of John-117 in operational instructions (e.g.
        'You [John-117] manage the task queue') are unavoidable but rare
        enough that Exa won't pivot to Halopedia for them."""
        from heartbeat import _strip_persona_backstory

        soul = "## Marketing Mode\nJohn-117 drafts comments for Alex's products.\n"
        stripped = _strip_persona_backstory(soul)
        assert "Marketing Mode" in stripped

    def test_empty_soul_returns_empty(self):
        from heartbeat import _strip_persona_backstory

        assert _strip_persona_backstory("") == ""
        assert _strip_persona_backstory("   ") == ""


# ─── Work Prompt Persona Routing ──────────────────────────────────


@pytest.mark.usefixtures("marketing_persona")
class TestWorkPromptPersonaRouting:
    """Search-tier work prompts must be clean of Halo character noise.
    Non-search work prompts keep the full persona so John-117 stays in
    character for direct responses."""

    _FAKE_SOUL = (
        "You are John-117.\n\n"
        "## Who You Are\n"
        "- Master Chief Petty Officer John-117 — Spartan-II super-soldier\n"
        "- Eridanus II, Cortana, MJOLNIR\n\n"
        "## Your Character\n"
        "- Feared by the Covenant\n\n"
        "## What You Can Do\n"
        "- Manage tasks for Alex\n"
    )

    @patch.dict("os.environ", FAKE_ENV)
    @patch("heartbeat._load_soul")
    def test_search_prompt_omits_halo_character_tokens(self, mock_soul, brain_db):
        import asyncio

        from heartbeat import _build_work_prompt

        mock_soul.return_value = self._FAKE_SOUL
        prompt = asyncio.run(
            _build_work_prompt(
                "Research AI agent frameworks shipping this week",
                web_search=True,
                brain_db=brain_db,
            )
        )
        lower = prompt.lower()
        for token in (
            "spartan",
            "master chief",
            "mjolnir",
            "cortana",
            "covenant",
            "eridanus",
        ):
            assert token not in lower, (
                f"search-tier prompt leaked Halo token {token!r} — Exa "
                f"will return Halopedia citations again"
            )

    @patch.dict("os.environ", FAKE_ENV)
    @patch("heartbeat._load_soul")
    def test_non_search_prompt_keeps_full_persona(self, mock_soul, brain_db):
        """Regression guard: direct chat (no web search) still needs the
        full John-117 character for in-character replies. The strip only
        applies to search-tier routes."""
        import asyncio

        from heartbeat import _build_work_prompt

        mock_soul.return_value = self._FAKE_SOUL
        prompt = asyncio.run(
            _build_work_prompt(
                "Summarize the current task queue", web_search=False, brain_db=brain_db
            )
        )
        # Persona character tokens should appear (soul.md is loaded in full)
        assert "Master Chief" in prompt
        assert "Spartan-II" in prompt


# ─── Research Router ──────────────────────────────────────────────


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestResearchRouter:
    """Research-shaped tasks route to the web-capable orchestrator
    instead of the tool-less chat LLM."""

    def setup_method(self):
        reset_state()

    @patch("research.orchestrate_research", new_callable=AsyncMock)
    def test_research_task_runs_orchestrator(self, mock_orch):
        import asyncio

        mock_orch.return_value = {
            "findings": [
                {
                    "channel": "discourse",
                    "title": "How do you capture trade-skill knowledge?",
                    "url": "https://reddit.com/r/trades/x",
                    "relevance": 9,
                    "summary": "field-capture discussion",
                }
            ]
        }
        result = asyncio.run(
            research_router._try_research_task(
                "Search Reddit for live threads on trade-skill knowledge capture"
            )
        )
        assert result is not None
        assert "reddit.com/r/trades/x" in result
        mock_orch.assert_called_once()
        assert mock_orch.call_args.kwargs["channels"] == [
            "discourse",
            "code",
            "discourse_web",
        ]

    def test_non_research_task_returns_none(self):
        import asyncio

        assert (
            asyncio.run(research_router._try_research_task("Check z.ai pricing"))
            is None
        )
        assert asyncio.run(research_router._try_research_task("Reply to Alex")) is None

    @patch("research.orchestrate_research", new_callable=AsyncMock)
    def test_content_idea_task_not_hijacked_by_research_router(self, mock_orch):
        """The content-idea template quotes research words ("research on",
        "surfaced", "Reddit/HN comment") but is a drafting job for the LLM.
        The orchestrator must not steal it and re-run research."""
        import asyncio

        desc = (
            "Content idea for claude-night-market: research on 'trade-skill "
            'capture\' surfaced "TRIZ analogies" (). Draft three angles - '
            "(1) technical post, (2) useful Reddit/HN comment, (3) X thread."
        )
        result = asyncio.run(research_router._try_research_task(desc))
        assert result is None
        mock_orch.assert_not_called()

    @patch("research.orchestrate_research", new_callable=AsyncMock)
    def test_findings_header_does_not_echo_description(self, mock_orch):
        """The digest line already shows the task description above the
        result; echoing it inside the result header just doubles the text
        and crowds the blocked-detector's 400-char head window."""
        import asyncio

        mock_orch.return_value = {
            "findings": [
                {
                    "channel": "discourse",
                    "title": "What chrome extensions do trades use?",
                    "url": "https://reddit.com/r/trades/x",
                }
            ]
        }
        result = asyncio.run(
            research_router._try_research_task(
                "Search Reddit for live threads on trade-skill knowledge capture"
            )
        )
        assert result is not None
        assert result.startswith("Research findings (1):")
        assert "trade-skill knowledge capture" not in result
        assert "reddit.com/r/trades/x" in result

    @patch("research.orchestrate_research", new_callable=AsyncMock)
    def test_no_findings_reported(self, mock_orch):
        import asyncio

        mock_orch.return_value = {"findings": []}
        result = asyncio.run(
            research_router._try_research_task(
                "research web articles on tacit knowledge"
            )
        )
        assert result is not None
        assert "no findings" in result.lower()

    @patch("research.orchestrate_research", new_callable=AsyncMock)
    def test_orchestrator_failure_falls_back_to_llm(self, mock_orch):
        import asyncio

        mock_orch.side_effect = RuntimeError("channels down")
        result = asyncio.run(
            research_router._try_research_task(
                "find reddit threads on chrome extensions"
            )
        )
        assert result is None

    @patch("research.orchestrate_research", new_callable=AsyncMock)
    def test_heartbeat_processes_research_task_via_orchestrator(
        self, mock_orch, app, brain_db, client
    ):
        """A queued research task completes with real citable URLs, and
        the heartbeat response stays silent (digest carries it)."""
        import time as _t

        from app import TaskCreate as TC
        from app import create_task

        heartbeat._proactive_state["stale_tasks"] = _t.monotonic()
        heartbeat._proactive_state["llm_thinking"] = _t.monotonic()

        mock_orch.return_value = {
            "findings": [
                {
                    "channel": "discourse",
                    "title": "HN: Tools for capturing field knowledge",
                    "url": "https://news.ycombinator.com/item?id=1",
                    "relevance": 8,
                    "summary": "hn thread",
                }
            ]
        }
        t = create_task(
            TC(
                description=(
                    "Search Reddit and HN for live threads on trade-skill "
                    "knowledge capture"
                ),
                priority=1,
            ),
            brain_db=brain_db,
        )

        r = client.post(
            "/v1/chat/completions",
            json=self._hb_body(),
            headers=AUTH_HEADER,
        )
        assert r.status_code == 200
        assert r.json()["choices"][0]["message"]["content"] == "NO_REPLY"

        done = brain_db.get_task(t["id"])
        assert done["status"] == "completed"
        assert "news.ycombinator.com" in done["result"]
        mock_orch.assert_called_once()

    @staticmethod
    def _hb_body():
        return {
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "clawrange heartbeat: run the scheduled checks in the "
                        "monitor scratch. do not infer or repeat old tasks "
                        "from prior chats. if nothing needs attention, reply "
                        "with exactly: heartbeat_ok"
                    ),
                }
            ]
        }


# ─── Heartbeat Interceptor ──────────────────────────────────────


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestHeartbeatInterceptor:
    """Verify heartbeat messages are handled in Python, not forwarded to LLM."""

    def setup_method(self):
        reset_state()

    def test_heartbeat_intercepted_no_llm_call(self, client):
        """Heartbeat message should NOT call the LLM provider for basic checks."""
        import time as _time

        # Suppress proactive LLM thinking so we only test deterministic path
        heartbeat._proactive_state["stale_tasks"] = _time.monotonic()
        heartbeat._proactive_state["llm_thinking"] = _time.monotonic()

        mock_caller = AsyncMock(return_value=mock_response(200))
        with patch("llm._call_provider", mock_caller):
            r = client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
            assert r.status_code == 200
            mock_caller.assert_not_called()

    def test_automation_job_heartbeat_is_intercepted(self, client):
        """GIVEN the heartbeat as OpenClaw 2026.11.6 automations send it,
        tagged [cron:<id> <name>]
        WHEN it reaches the proxy with nothing to report
        THEN no LLM is called and the reply is the quiet NO_REPLY token."""
        import time as _time

        heartbeat._proactive_state["stale_tasks"] = _time.monotonic()
        heartbeat._proactive_state["llm_thinking"] = _time.monotonic()
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": CRON_TAGGED_HEARTBEAT,
                }
            ]
        }
        mock_caller = AsyncMock(return_value=mock_response(200))
        with patch("llm._call_provider", mock_caller):
            r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert r.status_code == 200
        mock_caller.assert_not_called()
        assert r.json()["choices"][0]["message"]["content"] == "NO_REPLY"

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_heartbeat_processes_pending_task_hourly_digest(
        self, mock_notify, app, brain_db, client
    ):
        """Task completions buffer into the hourly digest: no per-completion
        Telegram notification, silent heartbeat response, and the buffered
        result delivered as the next digest once the hour elapses."""
        import time as _time

        from app import TaskCreate as TC
        from app import create_task

        # Suppress proactive layers so only the pending task is processed
        heartbeat._proactive_state["stale_tasks"] = _time.monotonic()
        heartbeat._proactive_state["llm_thinking"] = _time.monotonic()

        create_task(
            TC(description="Test task for heartbeat", priority=2), brain_db=brain_db
        )

        mock_resp = mock_response(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": (
                                "Checked logs — no anomalies found in the last 24h."
                            ),
                        }
                    }
                ],
            },
        )
        mock_caller = AsyncMock(return_value=mock_resp)
        with patch("llm._call_provider", mock_caller):
            r = client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
            content = r.json()["choices"][0]["message"]["content"]
            assert content == "NO_REPLY"  # silent: completion buffered, not relayed
            mock_caller.assert_called_once()

        # No per-completion Telegram notification
        mock_notify.assert_not_called()

        tasks = brain_db.list_tasks()
        completed = [t for t in tasks if t["status"] == "completed"]
        assert len(completed) >= 1
        assert "no anomalies" in completed[0]["result"]

        # An hour later the digest delivers the buffered completion: the
        # item goes straight to Telegram and the relayed response is the
        # closing summary.
        digest._digest_state["last_flush"] = 0.0
        r = client.post(
            "/v1/chat/completions",
            json=HEARTBEAT_BODY,
            headers=AUTH_HEADER,
        )
        content = r.json()["choices"][0]["message"]["content"]
        assert "1 item(s) this hour" in content
        sent = [call.args[0] for call in mock_notify.await_args_list]
        assert any(
            "Test task for heartbeat" in text and "no anomalies" in text
            for text in sent
        )

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_digest_carries_long_results_unclipped(
        self, mock_notify, app, brain_db, client
    ):
        """Research-shaped results ran past the old 500-char digest clip and
        arrived cut mid-word. A result now gets most of a Telegram message:
        the sentinel at char 2,000 must survive, bounded by the send limit."""
        import time as _time

        from app import TaskCreate as TC
        from app import create_task

        heartbeat._proactive_state["stale_tasks"] = _time.monotonic()
        heartbeat._proactive_state["llm_thinking"] = _time.monotonic()

        create_task(TC(description="Long result task", priority=2), brain_db=brain_db)

        long_result = (
            "Filler sentence. " * 125
            + "PAST-OLD-CLIP survives past the old 500-char cut. "
            + "Tail filler sentence. " * 125
        )
        mock_resp = mock_response(
            200,
            {"choices": [{"message": {"role": "assistant", "content": long_result}}]},
        )
        mock_caller = AsyncMock(return_value=mock_resp)
        with patch("llm._call_provider", mock_caller):
            r = client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
            assert r.status_code == 200

        digest._digest_state["last_flush"] = 0.0
        client.post(
            "/v1/chat/completions",
            json=HEARTBEAT_BODY,
            headers=AUTH_HEADER,
        )

        sent = [call.args[0] for call in mock_notify.await_args_list]
        assert any("PAST-OLD-CLIP" in text for text in sent)
        assert all(len(text) <= telegram.MAX_CHARS for text in sent)

    @patch("heartbeat._llm_suggest_task", new_callable=AsyncMock, return_value=None)
    @patch("llm._check_openrouter_balance", new_callable=AsyncMock)
    def test_low_balance_alert_not_recreated_after_completion(
        self, mock_balance, _mock_suggest, brain_db, client
    ):
        """A completed alert within 24h suppresses new alerts: the old
        pending-only dedup recreated the alert every cycle, spamming
        Telegram with a duplicate wall of text per heartbeat."""

        mock_balance.return_value = 3.0

        existing = brain_db.create_task(
            "Low balance alert: $3.00 remaining", priority=1
        )
        brain_db.complete_task(existing["id"], "noted", "completed")
        baseline = len(
            [
                t
                for t in brain_db.list_tasks()
                if "Low balance alert" in t["description"]
            ]
        )
        assert baseline == 1

        r = client.post(
            "/v1/chat/completions",
            json=HEARTBEAT_BODY,
            headers=AUTH_HEADER,
        )
        assert r.status_code == 200
        alerts = [
            t for t in brain_db.list_tasks() if "Low balance alert" in t["description"]
        ]
        assert len(alerts) == 1, (
            f"expected no new alert, got {[t['id'] for t in alerts]}"
        )
        assert alerts[0]["id"] == existing["id"]

    @patch("llm._call_provider", new_callable=AsyncMock)
    @patch("llm._check_openrouter_balance", new_callable=AsyncMock)
    def test_status_alert_closes_with_live_facts_not_llm(
        self, mock_balance, mock_caller, brain_db, client
    ):
        """A queued balance alert (e.g. a phantom negative recorded before
        the credits-API fix) completes with the LIVE balance from Python —
        the LLM never sees it, so it cannot dramatize stale numbers into
        an alarmist report."""
        import time as _time

        heartbeat._proactive_state["stale_tasks"] = _time.monotonic()
        heartbeat._proactive_state["llm_thinking"] = _time.monotonic()

        mock_balance.return_value = 28.69
        t = brain_db.create_task("Low balance alert: $-1.33 remaining", priority=1)

        r = client.post(
            "/v1/chat/completions",
            json=HEARTBEAT_BODY,
            headers=AUTH_HEADER,
        )
        assert r.status_code == 200
        mock_caller.assert_not_called()  # no LLM for status alerts

        done = brain_db.get_task(t["id"])
        assert done["status"] == "completed"
        assert "$28.69" in done["result"]
        assert "openrouter active" in done["result"]
        assert "-1.33" not in done["result"]

    @patch("llm._call_provider", new_callable=AsyncMock)
    @patch("llm._check_openrouter_balance", new_callable=AsyncMock)
    def test_tier_recovery_alert_closes_with_live_state(
        self, mock_balance, mock_caller, brain_db, client
    ):
        """Tier-recovery alert tasks also close in Python with the current
        circuit state."""
        import time as _time

        heartbeat._proactive_state["stale_tasks"] = _time.monotonic()
        heartbeat._proactive_state["llm_thinking"] = _time.monotonic()

        mock_balance.return_value = 28.69
        t = brain_db.create_task(
            "Investigate tier recovery: openrouter-free", priority=2
        )

        r = client.post(
            "/v1/chat/completions",
            json=HEARTBEAT_BODY,
            headers=AUTH_HEADER,
        )
        assert r.status_code == 200
        mock_caller.assert_not_called()

        done = brain_db.get_task(t["id"])
        assert done["status"] == "completed"
        assert "openrouter-free" in done["result"]
        assert "recovered (circuit closed)" in done["result"]

    def test_heartbeat_silent_when_no_issues(self, client):
        """With no pending tasks, no infra issues, and proactive checks
        not yet due, reply NO_REPLY: the token OpenClaw automations treat
        as a quiet result (an empty reply can surface a missing-answer notice)."""
        # Mark all proactive checks as just-ran so they don't fire
        import time as _time

        heartbeat._proactive_state["stale_tasks"] = _time.monotonic()
        heartbeat._proactive_state["llm_thinking"] = _time.monotonic()

        r = client.post(
            "/v1/chat/completions",
            json=HEARTBEAT_BODY,
            headers=AUTH_HEADER,
        )
        content = r.json()["choices"][0]["message"]["content"]
        assert content == "NO_REPLY"

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_heartbeat_stale_task_detection(self, mock_notify, brain_db, client):
        """Heartbeat processes stale pending tasks and creates nudge tasks."""
        import llm

        # Ensure stale_tasks check is ready to fire
        heartbeat._proactive_state.pop("stale_tasks", None)
        # Suppress LLM thinking
        heartbeat._proactive_state["llm_thinking"] = __import__("time").monotonic()

        from datetime import timedelta

        # Create a task and backdate its created_at to 5 hours ago
        old_task = brain_db.create_task("old task from earlier")
        old_time = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
        brain_db._conn.execute(
            "UPDATE tasks SET created_at = ? WHERE id = ?",
            (old_time, old_task["id"]),
        )
        brain_db._conn.commit()

        # The LLM must answer: an unreachable LLM re-queues the task (G5).
        with patch.object(llm, "_llm_call", AsyncMock(return_value="Reviewed it.")):
            r = client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
        content = r.json()["choices"][0]["message"]["content"]
        # The stale task is processed and buffered into the digest; the
        # heartbeat response itself stays silent.
        assert content == "NO_REPLY"
        statuses = {t["id"]: t["status"] for t in brain_db.list_tasks()}
        assert statuses[old_task["id"]] == "completed"

        # ...and the completion surfaces in the next hourly digest
        digest._digest_state["last_flush"] = 0.0
        r = client.post(
            "/v1/chat/completions",
            json=HEARTBEAT_BODY,
            headers=AUTH_HEADER,
        )
        content = r.json()["choices"][0]["message"]["content"]
        # The item goes straight to Telegram; the relayed response summarizes.
        assert "this hour" in content
        sent = [call.args[0] for call in mock_notify.await_args_list]
        assert any("old task from earlier" in text for text in sent)

    @patch(
        "heartbeat._current_thinking_subjects",
        return_value=["Strix Halo 128GB"],
    )
    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_heartbeat_llm_thinking(self, mock_notify, _subjects, brain_db, client):
        """The heartbeat asks the LLM for a task suggestion when due."""

        # Ensure LLM thinking is ready to fire, stale tasks is not
        heartbeat._proactive_state.pop("llm_thinking", None)
        heartbeat._proactive_state["stale_tasks"] = __import__("time").monotonic()

        mock_resp = mock_response(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": (
                                "Research Reddit threads on Strix Halo 128GB "
                                "inference speed"
                            ),
                        }
                    }
                ],
            },
        )
        mock_caller = AsyncMock(return_value=mock_resp)
        with patch("llm._call_provider", mock_caller):
            r = client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
            content = r.json()["choices"][0]["message"]["content"]
            assert content == "NO_REPLY"  # created tasks buffer into the digest

            # Once the digest hour elapses the suggestion is delivered
            digest._digest_state["last_flush"] = 0.0
            r = client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
            content = r.json()["choices"][0]["message"]["content"]
            assert "this hour" in content
            sent = [call.args[0] for call in mock_notify.await_args_list]
            assert any("Strix Halo 128GB" in text for text in sent)

        all_tasks = brain_db.list_tasks()
        llm_tasks = [t for t in all_tasks if "Strix Halo 128GB" in t["description"]]
        assert len(llm_tasks) == 1

    def _think_with(self, suggestion: str, *, brain_db, client) -> list[dict]:
        """Run one heartbeat whose LLM thinking returns `suggestion`."""

        heartbeat._proactive_state.pop("llm_thinking", None)
        heartbeat._proactive_state["stale_tasks"] = time.monotonic()
        with (
            patch.dict("os.environ", {"HEARTBEAT_LLM_SUGGEST": "1"}),
            patch(
                "heartbeat._current_thinking_subjects",
                return_value=TestGroundedThinking.SUBJECTS,
            ),
            patch(
                "heartbeat._llm_suggest_task",
                new_callable=AsyncMock,
                return_value=suggestion,
            ),
        ):
            r = client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
        assert r.json()["choices"][0]["message"]["content"] == "NO_REPLY"
        return [t for t in brain_db.list_tasks() if t["description"] == suggestion]

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_heartbeat_thinking_off_switch(
        self, _notify, monkeypatch, brain_db, client
    ):
        """HEARTBEAT_LLM_SUGGEST=0 stops self-invented work entirely."""
        monkeypatch.setenv("HEARTBEAT_LLM_SUGGEST", "0")
        suggestion = (
            "Query ClawRange FastAPI workflows documentation and best practices "
            "to identify optimization patterns"
        )

        heartbeat._proactive_state.pop("llm_thinking", None)
        heartbeat._proactive_state["stale_tasks"] = time.monotonic()
        with patch(
            "heartbeat._llm_suggest_task",
            new_callable=AsyncMock,
            return_value=suggestion,
        ) as sug:
            client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
        sug.assert_not_awaited()
        assert not [t for t in brain_db.list_tasks() if t["description"] == suggestion]

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_heartbeat_drops_ungrounded_task(self, _notify, brain_db, client):
        """The real 23d5f755: needs internal docs no worker path can read."""
        suggestion = TestGroundedThinking.INVENTED[0]
        assert self._think_with(suggestion, brain_db=brain_db, client=client) == []

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_heartbeat_queues_grounded_task(self, _notify, brain_db, client):
        suggestion = TestGroundedThinking.LEGIT[0]
        assert len(self._think_with(suggestion, brain_db=brain_db, client=client)) == 1

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_heartbeat_skips_thinking_without_subjects(self, _notify, client):

        heartbeat._proactive_state.pop("llm_thinking", None)
        heartbeat._proactive_state["stale_tasks"] = time.monotonic()
        with (
            patch("heartbeat._current_thinking_subjects", return_value=[]),
            patch("heartbeat._llm_suggest_task", new_callable=AsyncMock) as sug,
        ):
            client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
        sug.assert_not_awaited()

    def test_heartbeat_llm_thinking_graceful_failure(self, client):
        """LLM failure during thinking doesn't break the heartbeat."""

        heartbeat._proactive_state.pop("llm_thinking", None)
        heartbeat._proactive_state["stale_tasks"] = __import__("time").monotonic()

        mock_caller = AsyncMock(side_effect=Exception("network error"))
        with patch("llm._call_provider", mock_caller):
            r = client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
            # Should still return silent — LLM failure doesn't break heartbeat
            content = r.json()["choices"][0]["message"]["content"]
            assert content == "NO_REPLY"

    def test_llm_call_total_deadline_caps_tier_hangs(self):
        """_llm_call must enforce a total deadline across tiers.

        Regression: the heartbeat path (``_handle_heartbeat`` ->
        ``_llm_work_task``/``_llm_suggest_task`` -> ``_llm_call``) iterated
        tiers sequentially with a 45s per-call httpx timeout and no aggregate
        cap. A slow/hung provider compounded to ~135s (3 tiers x 45s), blocking
        the heartbeat request past the upstream OpenClaw client timeout — which
        surfaced "LLM request timed out" alerts from the Telegram heartbeat.
        Unlike ``test_heartbeat_llm_thinking_graceful_failure`` (instant
        exception), this exercises a *slow* provider so the compounding shows.
        """
        import asyncio
        import time as _time

        import llm

        async def _hang(provider, models, body, api_key, deadline=None):
            # Far slower than the (shrunk) deadline: a hung provider. One tier
            # alone takes 5s without the cap, so the 2s bound below leaves a
            # loaded machine (parallel tests) 1.7s of scheduling headroom.
            await asyncio.sleep(5)
            return mock_response(200)

        original = llm.LLM_CALL_DEADLINE
        llm.LLM_CALL_DEADLINE = 0.3
        try:
            with patch("llm._call_provider", _hang):
                start = _time.monotonic()
                result = asyncio.run(llm._llm_call("ping", max_tokens=10))
                elapsed = _time.monotonic() - start
        finally:
            llm.LLM_CALL_DEADLINE = original

        # Deadline hit -> no usable text, treated as a graceful miss upstream.
        assert result is None
        # Bounded by the deadline, NOT even one 5s tier (3 tiers x 5s before).
        assert elapsed < 2.0, (
            f"_llm_call blocked {elapsed:.2f}s — deadline not enforced"
        )


class TestSemanticDedup:
    """Tests for keyword-overlap task deduplication."""

    def test_extract_keywords_filters_stop_words(self):
        kw = heartbeat._extract_keywords(
            "Review the ClawRange tier allocation for current balance"
        )
        assert "the" not in kw
        assert "for" not in kw
        assert "clawrange" in kw
        assert "tier" in kw
        assert "allocation" in kw
        assert "balance" in kw

    def test_extract_keywords_skips_short_words(self):
        kw = heartbeat._extract_keywords("go do it now")
        assert "go" not in kw
        assert "do" not in kw
        assert "it" not in kw
        assert "now" in kw

    def test_semantic_dedup_catches_rephrased_tasks(self):
        """Two differently worded tier-review tasks should be flagged as duplicates."""
        from heartbeat import _has_recent_task

        queue = [
            {
                "id": "abc123",
                "description": (
                    "Review ClawRange tier allocation against current MSP client load"
                ),
                "status": "pending",
                "priority": 3,
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]
        # Rephrased version of the same task
        similar = "Review ClawRange service tier balance and flag approaching limits"
        assert _has_recent_task(queue, similar) is True

    def test_semantic_dedup_allows_different_tasks(self):
        """Genuinely different tasks should not be flagged as duplicates."""
        from heartbeat import _has_recent_task

        queue = [
            {
                "id": "abc123",
                "description": (
                    "Review ClawRange tier allocation against MSP client load"
                ),
                "status": "pending",
                "priority": 3,
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]
        different = "Send weekly invoice summary to accounting team"
        assert _has_recent_task(queue, different) is False

    def test_semantic_dedup_ignores_expired_tasks(self):
        """Tasks older than the cutoff should not block new ones."""
        from heartbeat import _has_recent_task

        old_time = (
            datetime.now(UTC) - __import__("datetime").timedelta(hours=25)
        ).isoformat()
        queue = [
            {
                "id": "abc123",
                "description": (
                    "Review ClawRange tier allocation against MSP client load"
                ),
                "status": "pending",
                "priority": 3,
                "created_at": old_time,
            }
        ]
        similar = "Review ClawRange service tier balance and limits"
        assert _has_recent_task(queue, similar) is False

    @pytest.mark.parametrize(
        ("existing", "suggestion"),
        [
            (
                "Review ClawRange tier allocation against MSP client load",
                "Review ClawRange service tier balance and limits",
            ),
            ("Send weekly invoice summary", "Draft blog outline on homelab"),
            ("Draft LinkedIn post", "Draft post"),
            ("the and of", "Draft LinkedIn post about caching"),
        ],
    )
    def test_recent_task_dedup_uses_the_shared_overlap_rule(self, existing, suggestion):
        """S11: the heartbeat dedup and the waiting-on-you footer share one
        keyword-overlap rule, so they agree on every pair."""
        task = {"description": existing, "created_at": datetime.now(UTC).isoformat()}
        expected = heartbeat._descriptions_overlap({"description": suggestion}, task)
        assert heartbeat._has_recent_task([task], suggestion) is expected

    def test_recent_task_dedup_delegates_to_descriptions_overlap(self, monkeypatch):
        """S11: _has_recent_task carries no private copy of the rule."""
        calls = []
        monkeypatch.setattr(
            heartbeat,
            "_descriptions_overlap",
            lambda a, b: calls.append((a, b)) or True,
        )
        task = {"description": "zzz", "created_at": datetime.now(UTC).isoformat()}
        assert heartbeat._has_recent_task([task], "qqq") is True
        assert calls == [({"description": "qqq"}, task)]

    def test_llm_thinking_interval_is_fifteen_minutes(self):
        """Verify LLM thinking interval is 900s (15 min), not 300s."""
        from heartbeat import _PROACTIVE_INTERVALS

        assert _PROACTIVE_INTERVALS["llm_thinking"] == 900


class TestTaskNeedsWeb:
    """Keyword-driven detection that decides if a task needs live web data."""

    def test_keyword_match_triggers_web_search(self):
        """
        GIVEN a task description containing a known web-search keyword
        WHEN _task_needs_web is called
        THEN it returns True so the work runner enables web search.
        """
        from heartbeat import _task_needs_web

        for desc in (
            "Find recent reddit posts about MSP pricing",
            "Search for latest hacker news on Claude",
            "Scan Lobsters for new self-hosted tools",
            "Trending posts on x.com today",
            "Give me a rundown of the news",
        ):
            assert _task_needs_web(desc) is True, f"expected web for: {desc!r}"

    def test_no_keyword_returns_false(self):
        """
        GIVEN a task description with no web-search keywords
        WHEN _task_needs_web is called
        THEN it returns False so the LLM answers from training data.
        """
        from heartbeat import _task_needs_web

        for desc in (
            "Summarize today's standup notes",
            "Draft the invoice for Acme Co",
            "Compute the next maintenance window",
            "Review the brain entries for client X",
        ):
            assert _task_needs_web(desc) is False, f"unexpected web for: {desc!r}"

    def test_match_is_case_insensitive(self):
        """Keyword detection lowercases the input — REDDIT and Reddit must both
        match."""
        from heartbeat import _task_needs_web

        assert _task_needs_web("Scan REDDIT for promo opportunities") is True
        assert _task_needs_web("scan reddit for promo opportunities") is True

    def test_keyword_set_locks_in_known_keywords(self):
        """
        Lock the canonical keyword set. If a keyword is removed, this fails so
        the change becomes a conscious decision rather than silent drift.
        """
        from heartbeat import _WEB_SEARCH_KEYWORDS

        # Anchors that must remain — adding new keywords is fine, deletions need
        # an explicit human review since downstream tasks rely on them.
        anchors = {"reddit", "search", "news", "trending", "scan", "web"}
        missing = anchors - _WEB_SEARCH_KEYWORDS
        assert not missing, f"web-search anchor keywords removed: {missing}"


class TestLlmWorkTaskRouting:
    """_llm_work_task wires _task_needs_web into _llm_call with the right max_tokens."""

    @patch.dict("os.environ", FAKE_ENV)
    def test_web_task_uses_1500_max_tokens_and_web_search(self, brain_db):
        """
        GIVEN a task description that triggers web search
        WHEN _llm_work_task runs
        THEN _llm_call is invoked with max_tokens=1500 and web_search=True
             (1500 was lifted from 500 so detailed link lists fit in Telegram).
        """
        import asyncio

        import llm

        captured = {}

        async def fake_call(prompt, max_tokens, web_search=False):
            captured["max_tokens"] = max_tokens
            captured["web_search"] = web_search
            captured["prompt"] = prompt
            return "ok"

        async def fake_prompt(desc, web_search=False, brain_db=None):
            return f"PROMPT[{web_search}]: {desc}"

        with (
            patch.object(llm, "_llm_call", side_effect=fake_call),
            patch.object(heartbeat, "_build_work_prompt", side_effect=fake_prompt),
        ):
            result = asyncio.run(
                heartbeat._llm_work_task("Scan reddit for MSP pain points", brain_db)
            )

        assert result == "ok"
        assert captured["max_tokens"] == 1500
        assert captured["web_search"] is True

    @patch.dict("os.environ", FAKE_ENV)
    def test_non_web_task_uses_500_max_tokens(self, brain_db):
        """
        GIVEN a task description without web keywords
        WHEN _llm_work_task runs
        THEN _llm_call is invoked with max_tokens=500 and web_search=False.
        """
        import asyncio

        import llm

        captured = {}

        async def fake_call(prompt, max_tokens, web_search=False):
            captured["max_tokens"] = max_tokens
            captured["web_search"] = web_search
            return "summary"

        async def fake_prompt(desc, web_search=False, brain_db=None):
            return f"PROMPT[{web_search}]: {desc}"

        with (
            patch.object(llm, "_llm_call", side_effect=fake_call),
            patch.object(heartbeat, "_build_work_prompt", side_effect=fake_prompt),
        ):
            result = asyncio.run(
                heartbeat._llm_work_task("Summarize standup notes", brain_db)
            )

        assert result == "summary"
        assert captured["max_tokens"] == 500
        assert captured["web_search"] is False

    @patch.dict("os.environ", FAKE_ENV)
    @pytest.mark.usefixtures("marketing_persona")
    def test_empty_llm_response_raises_llm_unavailable(self, brain_db):
        """
        GIVEN _llm_call returns an empty string (all tiers down)
        WHEN _llm_work_task runs
        THEN it raises LLMUnavailable, so the heartbeat re-queues the task
             instead of storing an apology as its completed result.
        """
        import asyncio

        import llm

        async def fake_call(prompt, max_tokens, web_search=False):
            return ""

        async def fake_prompt(desc, web_search=False, brain_db=None):
            return "PROMPT"

        with (
            patch.object(llm, "_llm_call", side_effect=fake_call),
            patch.object(heartbeat, "_build_work_prompt", side_effect=fake_prompt),
        ):
            with pytest.raises(heartbeat.LLMUnavailable):
                asyncio.run(heartbeat._llm_work_task("Send weekly invoice", brain_db))


class TestBuildWorkPromptFormatting:
    """_build_work_prompt injects Telegram-format rules only when web_search
    is enabled."""

    @patch.dict("os.environ", FAKE_ENV)
    def test_web_search_branch_includes_telegram_format_rules(self, brain_db):
        """
        GIVEN web_search=True
        WHEN _build_work_prompt runs
        THEN the prompt contains Telegram-oriented format rules
             (numbered items, full URLs, suggested comments).
        """
        import asyncio

        with (
            patch.object(heartbeat, "_load_soul", return_value=""),
            patch.object(
                heartbeat,
                "_gather_system_state",
                new=AsyncMock(return_value="STATE"),
            ),
        ):
            prompt = asyncio.run(
                heartbeat._build_work_prompt(
                    "Find reddit threads", web_search=True, brain_db=brain_db
                )
            )

        assert "OUTPUT FORMAT (for Telegram delivery):" in prompt
        assert "Include full URLs" in prompt
        assert "suggested comment" in prompt
        assert "numbered items" in prompt.lower()

    @patch.dict("os.environ", FAKE_ENV)
    def test_non_web_search_branch_omits_telegram_format_rules(self, brain_db):
        """
        GIVEN web_search=False
        WHEN _build_work_prompt runs
        THEN no Telegram format rules are appended (saves tokens for tasks
             that don't return link lists).
        """
        import asyncio

        with (
            patch.object(heartbeat, "_load_soul", return_value=""),
            patch.object(
                heartbeat,
                "_gather_system_state",
                new=AsyncMock(return_value="STATE"),
            ),
        ):
            prompt = asyncio.run(
                heartbeat._build_work_prompt(
                    "Summarize standup", web_search=False, brain_db=brain_db
                )
            )

        assert "OUTPUT FORMAT (for Telegram delivery):" not in prompt
        assert "suggested comment" not in prompt

    @patch.dict("os.environ", FAKE_ENV)
    def test_url_invention_guard_always_present(self, brain_db):
        """
        Anti-hallucination guard for URLs is in the shared RULES block, so it
        must appear regardless of web_search flag. Locks in the wording the
        proxy relies on for grounding.
        """
        import asyncio

        with (
            patch.object(heartbeat, "_load_soul", return_value=""),
            patch.object(
                heartbeat,
                "_gather_system_state",
                new=AsyncMock(return_value="STATE"),
            ),
        ):
            for flag in (True, False):
                prompt = asyncio.run(
                    heartbeat._build_work_prompt(
                        "any task", web_search=flag, brain_db=brain_db
                    )
                )
                assert "Do NOT invent URLs" in prompt, f"missing for web={flag}"


BLOCKED_RESULT = """# Task: Record Alex's Focus Areas & Priorities

Status: BLOCKED — Need Input

## What I Found
- Brain is empty (no prior context on Alex's focus areas or clients)

## What I Need From You
To populate the brain accurately, I need you to tell me:
1. Client segments — Who do you work with?
2. Outreach priorities — What matters most this quarter?
"""


WORKED_RESULT = """Scanned r/msp for ticketing-automation threads over the last
24h. Three relevant posts, links below, each with a suggested comment.
"""


class TestNeedsInput:
    """A self-directed task that turns out to need Alex's private knowledge
    must not be dumped into Telegram as a 500-char non-answer.

    _is_non_answer() only fires under 300 chars, so a long, well-formatted
    "BLOCKED -- Need Input" essay sailed through and was relayed in full.
    """

    def test_detects_blocked_result(self):

        assert heartbeat._needs_input(BLOCKED_RESULT) is True

    def test_detects_hold_for_now_result(self):

        text = (
            "## Recommendation\n**Hold for now.** Before running this canary, "
            "we need:\n1. Confirmation the fix shipped\n\n## What I Need From You\n"
            "Should I wait for this info, or do you want me to dig in first?"
        )
        assert heartbeat._needs_input(text) is True

    def test_real_work_is_not_flagged(self):

        assert heartbeat._needs_input(WORKED_RESULT) is False

    def test_empty_result_is_not_flagged(self):

        assert heartbeat._needs_input("") is False

    def test_blocked_task_gets_compact_digest_line(self, monkeypatch):
        """The digest carries one line naming what stalled, not the essay."""

        line = heartbeat._blocked_digest_line(
            {
                "id": "73d5f106",
                "description": (
                    "Record Alex's current focus areas, client segments, and "
                    "outreach priorities into the brain"
                ),
            }
        )
        assert line.startswith("Blocked #73d5f106: needs your input —")
        assert len(line) <= 120
        assert "What I Need From You" not in line


class TestThinkingPromptDoesNotAskAlex:
    """An empty brain used to instruct the model to suggest knowledge-building
    tasks ("record a client"), which only Alex can answer. That closed a loop:
    empty brain -> suggest -> blocked -> brain still empty -> repeat hourly.
    """

    def _prompt(self, monkeypatch, *, brain_db):
        # _load_soul() reads /app/soul.md, absent under test -- without a soul
        # _build_thinking_prompt falls back to a short branch that carries
        # neither rule, so the assertions would pass vacuously.

        monkeypatch.setattr(heartbeat, "_load_soul", lambda: "You are Max.")
        return heartbeat._build_thinking_prompt(["skrills"], brain_db=brain_db)

    def test_prompt_does_not_ask_for_knowledge_building(self, monkeypatch, brain_db):
        assert "suggest tasks that BUILD knowledge" not in self._prompt(
            monkeypatch, brain_db=brain_db
        )

    @pytest.mark.usefixtures("marketing_persona")
    def test_prompt_forbids_tasks_needing_alex(self, monkeypatch, brain_db):
        assert "only Alex can supply" in self._prompt(monkeypatch, brain_db=brain_db)


class TestBlockedTaskStatus:
    def test_complete_task_accepts_blocked(self, brain_db):

        t = brain_db.create_task("needs alex input", priority=3)
        brain_db.complete_task(t["id"], "BLOCKED — Need Input", "blocked")
        got = brain_db.get_task(t["id"])
        assert got["status"] == "blocked"

    def test_blocked_task_is_not_pending(self, brain_db):
        """A blocked task must leave the pending queue or the heartbeat
        reworks it every cycle -- the loop this fix exists to break."""

        t = brain_db.create_task("needs alex input", priority=3)
        brain_db.complete_task(t["id"], "BLOCKED", "blocked")
        pending_ids = {x["id"] for x in brain_db.list_tasks(status="pending")}
        assert t["id"] not in pending_ids


class TestNeedsInputPrecision:
    """Guards found by running the detector over all 846 stored results.

    A first cut counted request-for-input phrases anywhere in the body and
    flagged 232 of 846 (27%) -- real deliverables, silently binned.
    """

    def test_prepared_work_naming_next_steps_is_not_blocked(self):
        """The work prompt asks the model to say "what Alex needs to do to
        finish it", so that phrasing appears in 208 real results."""

        text = (
            "# Draft comment for r/msp\n"
            "**Status:** Ready to post. Draft below.\n\n"
            "## What I Need From You\n"
            "Post it to the thread; I can't post on your behalf.\n"
        )
        assert heartbeat._needs_input(text) is False

    def test_blocked_subsection_does_not_bin_the_deliverable(self):
        """One blocked angle inside finished work is still finished work."""

        text = (
            "# Draft: Content Package\n"
            "**Status:** Ready for review. Three angles structured below.\n\n"
            + "Angle 1 detail. "
            * 40
            + "\n## Angle 2: Reddit comment (BLOCKED—needs live data)\n"
            "**What I need from you:** the positioning.\n"
        )
        assert heartbeat._needs_input(text) is False


# ─── Waiting-on-you digest footer ─────────────────────────────────
# A task that came back BLOCKED asked Alex a question. The ask-once
# design (blocked tasks leave the pending queue and dedup stops the
# LLM re-suggesting them) made the system go mute while waiting on an
# answer. The digest footer re-surfaces those questions until a later
# task answers them.


def _wtask(
    tid: str,
    desc: str,
    result: str = "",
    status: str = "completed",
    completed_at: datetime | None = None,
) -> dict:
    return {
        "id": tid,
        "description": desc,
        "result": result,
        "status": status,
        "completed_at": (completed_at or datetime.now(UTC)).isoformat(),
        "created_at": (completed_at or datetime.now(UTC)).isoformat(),
    }


class TestWaitingOnYouLines:
    def _lines(self, *tasks, now=None):

        return heartbeat._waiting_on_you_lines(list(tasks), now=now)

    def test_blocked_result_surfaces(self):
        """A recently completed task whose result declares BLOCKED gets a
        waiting line naming the task."""
        hour_ago = datetime.now(UTC) - timedelta(hours=1)
        lines = self._lines(
            _wtask(
                "abc12345",
                "Record Alex's focus areas",
                BLOCKED_RESULT,
                completed_at=hour_ago,
            )
        )
        assert len(lines) == 1
        assert "abc12345" in lines[0]
        assert "Record Alex's focus areas" in lines[0]
        assert lines[0].startswith("Waiting on you")

    def test_blocked_status_surfaces_even_without_signal_text(self):
        """Status='blocked' counts even if the result text lacks a
        detector signal (defense in depth: the detector is heuristic)."""
        hour_ago = datetime.now(UTC) - timedelta(hours=1)
        lines = self._lines(
            _wtask(
                "bbb22222",
                "Draft the launch email",
                "no signal here",
                status="blocked",
                completed_at=hour_ago,
            )
        )
        assert len(lines) == 1

    def test_superseded_by_later_success(self):
        """Once a later task with overlapping keywords completes
        successfully, the older blocked question is answered: drop it."""
        two_days_ago = datetime.now(UTC) - timedelta(days=2)
        one_day_ago = datetime.now(UTC) - timedelta(days=1)
        lines = self._lines(
            _wtask(
                "ccc33333",
                "Record Alex's focus areas and client segments",
                BLOCKED_RESULT,
                completed_at=two_days_ago,
            ),
            _wtask(
                "ddd44444",
                "Record Alex's focus areas and client segments",
                "Stored: focus areas, segments, priorities in the brain.",
                completed_at=one_day_ago,
            ),
        )
        assert lines == []

    def test_expired_after_window(self):
        """Blocked questions older than the 7-day window stop nagging."""
        eight_days_ago = datetime.now(UTC) - timedelta(days=8)
        lines = self._lines(
            _wtask(
                "eee55555", "Old question", BLOCKED_RESULT, completed_at=eight_days_ago
            )
        )
        assert lines == []

    def test_near_duplicates_keep_only_newest(self):
        """The LLM re-suggests the same blocked task after the dedup
        window expires; the footer must not stack both."""
        old = datetime.now(UTC) - timedelta(days=3)
        new = datetime.now(UTC) - timedelta(hours=2)
        lines = self._lines(
            _wtask(
                "fff66666",
                "Record Alex's current focus areas and segments",
                BLOCKED_RESULT,
                completed_at=old,
            ),
            _wtask(
                "7777777g",
                "Record Alex's current focus areas and segments",
                BLOCKED_RESULT,
                completed_at=new,
            ),
        )
        assert len(lines) == 1
        assert "7777777g" in lines[0]

    def test_caps_at_three(self):
        now = datetime.now(UTC)
        descs = [
            "Verify stripe billing handles usage overage",
            "Draft the github auth migration runbook",
            "Scan r/sideproject for launch feedback",
            "Export the CRM leads into notion",
            "Triage linear backlog by customer impact",
        ]
        tasks = [
            _wtask(
                f"t{i:08x}",
                desc,
                BLOCKED_RESULT,
                completed_at=now - timedelta(hours=i + 1),
            )
            for i, desc in enumerate(descs)
        ]
        assert len(self._lines(*tasks)) == 3


class TestGroundedThinking:
    """Self-invented work is welcome when the worker can do it: research on
    Reddit/GitHub/web about a subject that exists (a tracked project or a
    homelab deal target). INVENTED are real system tasks from 2026-09 that
    needed a CRM, billing data, a calendar or internal docs."""

    SUBJECTS = [
        "claude-night-market",
        "skrills",
        "simple-resume",
        "clawrange",
        "Strix Halo 128GB",
        "RTX 3090 24GB",
    ]
    INVENTED = [
        "Query ClawRange FastAPI workflows documentation and best practices "
        "to identify optimization patterns that could reduce Alex's task "
        "queue processing latency and LLM proxy call overhead.",
        "Query billing records and usage logs to calculate LLM proxy "
        "cost-per-transaction and identify which client segments",
        "Query CRM to identify which clients in the active segment haven't "
        "had contact in 60+ days, then surface their last interaction type",
        "Query ClawRange infrastructure costs (compute, storage, LLM proxy "
        "calls) against monthly budget targets",
        "Create a personal wellness check-in template (weekly cadence: sleep, "
        "exercise, stress, focus) and schedule it",
        "Audit ClawRange infrastructure for secret exposure in logs, "
        "environment variables, and API responses",
        "Search the web for the top 3 inactive clients from Q3",
        "I need more context to suggest a meaningful task. What's Alex "
        "currently working on?",
    ]
    LEGIT = [
        "Research recent Reddit threads on Strix Halo 128GB local inference "
        "speed with 70B models",
        "Search GitHub for resume generators similar to simple-resume and "
        "note features it lacks",
        "Scan r/ClaudeAI posts asking for plugin marketplaces where "
        "claude-night-market would be a useful answer",
    ]

    def test_drops_invented_tasks(self):
        from heartbeat import _is_grounded_suggestion

        for text in self.INVENTED:
            assert not _is_grounded_suggestion(text, self.SUBJECTS), text

    def test_keeps_runnable_research_on_real_subjects(self):
        from heartbeat import _is_grounded_suggestion

        for text in self.LEGIT:
            assert _is_grounded_suggestion(text, self.SUBJECTS), text

    def test_subjects_from_projects_and_deal_targets(self):
        from heartbeat import _thinking_subjects

        subjects = _thinking_subjects(
            [{"slug": "skrills"}, {"slug": "simple-resume"}],
            {
                "targets": [
                    {
                        "name": "Strix Halo 128GB (Ryzen AI Max+ 395)",
                        "query": "x",
                        "max_price_great": 1,
                    },
                    {
                        "name": "RTX 3090 24GB",
                        "query": "rtx 3090",
                        "max_price_great": 1,
                    },
                ]
            },
        )
        assert subjects == [
            "skrills",
            "simple-resume",
            "Strix Halo 128GB",
            "RTX 3090 24GB",
        ]

    def test_subjects_without_deals_block(self):
        from heartbeat import _thinking_subjects

        assert _thinking_subjects([{"slug": "skrills"}], None) == ["skrills"]

    def test_prompt_lists_subjects_and_capabilities(self, monkeypatch, brain_db):

        monkeypatch.setattr(heartbeat, "_load_soul", lambda: "You are Max.")
        prompt = heartbeat._build_thinking_prompt(
            self.SUBJECTS, "Stack gaps: vram: nothing with 24 GB+", brain_db=brain_db
        )
        for subject in self.SUBJECTS:
            assert subject in prompt
        assert "Reddit" in prompt and "GitHub" in prompt
        assert "Stack gaps: vram" in prompt
        assert "Focus area" not in prompt
        assert "client outreach" not in prompt


class TestGenericOperatorWording:
    """Without a configured name, prompts never fall back to a real person."""

    @pytest.fixture(autouse=True)
    def _starter(self, monkeypatch):
        import tenant_profile

        monkeypatch.delenv("CLAWRANGE_PROFILE", raising=False)
        monkeypatch.delenv("OPERATOR_NAME", raising=False)
        tenant_profile._ACTIVE.clear()
        yield
        tenant_profile._ACTIVE.clear()

    def test_fallback_names_the_operator_generically(self, monkeypatch, brain_db):
        """The give-up note after the LLM retry limit names the operator."""

        task = brain_db.create_task("Send weekly invoice")
        monkeypatch.setattr(
            heartbeat, "_llm_retry_counts", {task["id"]: heartbeat.LLM_RETRY_LIMIT - 1}
        )
        monkeypatch.setattr(
            llm, "_check_openrouter_balance", AsyncMock(return_value=50.0)
        )
        with (
            patch.object(llm, "_llm_call", AsyncMock(return_value="")),
            patch.object(heartbeat, "_build_work_prompt", AsyncMock(return_value="P")),
        ):
            asyncio.run(heartbeat._handle_heartbeat(brain_db=brain_db))
        result = brain_db.get_task(task["id"])["result"]
        # The starter profile's placeholder owner.name is "Operator".
        assert "Operator should handle it manually" in result
        assert "Alex" not in result

    def test_no_persona_hygiene_without_config(self):
        soul = "## Who You Are\nlore\n## What You Can Do\njob"
        assert heartbeat._strip_persona_backstory(soul) == soul
        assert not llm._is_persona_citation("https://halopedia.test", "x")
        assert heartbeat._operator_label() == "OPERATOR"

    def test_profile_without_owner_says_the_operator(self):
        import tenant_profile

        profile = tenant_profile.Profile(name="x", raw={"assistant": {}})
        assert tenant_profile.operator_name(profile) == "the operator"


def test_sentence_start_keeps_multi_word_names():
    # str.capitalize would turn "Mary Ann" into "Mary ann".
    assert heartbeat._sentence_start("Mary Ann") == "Mary Ann"
    assert heartbeat._sentence_start("the operator") == "The operator"
    assert heartbeat._sentence_start("") == ""


class TestLoadSoulPrefersRenderedWorkspace:
    """The proxy's own soul.md is a read-only bind of the repo template, so
    approved learnings (rendered into the OpenClaw workspace) never reached
    heartbeat prompts. Prefer the rendered workspace copy when present."""

    def test_workspace_soul_wins(self, tmp_path, monkeypatch):

        (tmp_path / "workspace").mkdir()
        (tmp_path / "workspace" / "SOUL.md").write_text("rendered soul\n")
        monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path))
        assert heartbeat._load_soul() == "rendered soul"

    def test_falls_back_to_bundled_soul(self, tmp_path, monkeypatch):

        bundled = tmp_path / "soul.md"
        bundled.write_text("bundled soul\n")
        monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "missing"))
        monkeypatch.setattr(heartbeat, "_SOUL_MD_PATH", bundled)
        assert heartbeat._load_soul() == "bundled soul"


class TestNextHeartbeatTask:
    """The heartbeat must only claim tasks it owns. `research:tome:` tasks
    belong to the local tome bridge; persona and income `[DRAFT]` tasks wait
    for the operator. Claiming them answered them with the free-tier LLM
    before their real consumer ever saw them."""

    def test_skips_tome_and_draft_tasks(self):

        pending = [
            {"id": "a", "description": "research:tome: agent platforms"},
            {"id": "b", "description": "[research:tome] x"},
            {"id": "c", "description": "Research via tome: y"},
            {"id": "d", "description": "[DRAFT] persona persona enhancement (Tone): x"},
            {"id": "e", "description": "[DRAFT] income: weekly strategy review"},
            {"id": "f", "description": "check disk usage"},
        ]
        assert heartbeat._next_heartbeat_task(pending)["id"] == "f"

    def test_comment_drafts_stay_heartbeat_owned(self):
        """Comment-draft tasks instruct the LLM worker to write the reply."""

        pending = [{"id": "a", "description": "[DRAFT] Comment draft for x on y."}]
        assert heartbeat._next_heartbeat_task(pending)["id"] == "a"

    def test_none_when_only_foreign_tasks(self):

        pending = [{"id": "a", "description": "[DRAFT] income: weekly review"}]
        assert heartbeat._next_heartbeat_task(pending) is None


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestHeartbeatLeavesForeignTasks:
    def setup_method(self):
        reset_state()

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_tome_task_stays_pending(self, _notify, brain_db, client):
        import time as _time

        heartbeat._proactive_state["stale_tasks"] = _time.monotonic()
        heartbeat._proactive_state["llm_thinking"] = _time.monotonic()
        t = brain_db.create_task("research:tome: agent platforms")
        caller = AsyncMock(return_value=mock_response(200))
        with patch("llm._call_provider", caller):
            client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
        assert brain_db.get_task(t["id"])["status"] == "pending"


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestHeartbeatRobustness:
    def setup_method(self):
        reset_state()
        for key in ("stale_tasks", "llm_thinking"):
            heartbeat._proactive_state[key] = time.monotonic()

    def _beat(self, *, client):
        return client.post(
            "/v1/chat/completions",
            json=HEARTBEAT_BODY,
            headers=AUTH_HEADER,
        )

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_work_exception_fails_task_and_beat_continues(self, _n, brain_db, client):

        t = brain_db.create_task("Test task for heartbeat")
        with patch(
            "heartbeat._llm_work_task", AsyncMock(side_effect=RuntimeError("boom"))
        ):
            r = self._beat(client=client)
        assert r.status_code == 200
        got = brain_db.get_task(t["id"])
        assert got["status"] == "failed"
        assert "boom" in got["result"]

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_claim_valueerror_skips_task_without_failing_it(self, _n, brain_db, client):

        t = brain_db.create_task("Test task for heartbeat")
        work = AsyncMock(return_value="done")
        with (
            patch.object(brain_db, "claim_task", side_effect=ValueError("claimed")),
            patch("heartbeat._llm_work_task", work),
        ):
            r = self._beat(client=client)
        assert r.status_code == 200
        work.assert_not_called()
        assert brain_db.get_task(t["id"])["status"] == "pending"

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_claim_falsy_skips_task(self, _n, brain_db, client):

        brain_db.create_task("Test task for heartbeat")
        work = AsyncMock(return_value="done")
        with (
            patch.object(brain_db, "claim_task", return_value=None),
            patch("heartbeat._llm_work_task", work),
        ):
            assert self._beat(client=client).status_code == 200
        work.assert_not_called()

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_complete_valueerror_tolerated(self, _n, brain_db, client):

        brain_db.create_task("Test task for heartbeat")
        with (
            patch("heartbeat._llm_work_task", AsyncMock(return_value="ok")),
            patch.object(brain_db, "complete_task", side_effect=ValueError("gone")),
        ):
            assert self._beat(client=client).status_code == 200

    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_overall_work_deadline(self, _n, monkeypatch, brain_db, client):

        monkeypatch.setenv("HEARTBEAT_WORK_DEADLINE", "0.05")
        t = brain_db.create_task("Test task for heartbeat")

        async def hang(_desc):
            await asyncio.sleep(10)

        with patch("heartbeat._llm_work_task", hang):
            r = self._beat(client=client)
        assert r.status_code == 200
        assert brain_db.get_task(t["id"])["status"] == "failed"
