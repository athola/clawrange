"""Tests for the LLM proxy with three-tier fallback."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.responses import JSONResponse

import heartbeat
import llm
import llm_proxy
import provider_errors
import reply_filters
import telegram
from tests.helpers import (
    AUTH_HEADER,
    CRON_TAGGED_HEARTBEAT,
    FAKE_ENV,
    SUB_USAGE_LIMIT,
    mock_response,
    reset_state,
)

CHAT_BODY = {
    "messages": [{"role": "user", "content": "hello"}],
}


# ─── Provider mock helpers ────────────────────────────────────────


async def _all_succeed(provider, models, body, api_key, deadline=None):
    return mock_response(200)


async def _openrouter_rate_limited(provider, models, body, api_key, deadline=None):
    if provider == "openrouter":
        return mock_response(429, {"error": "rate limited"})
    return mock_response(200)


async def _all_rate_limited(provider, models, body, api_key, deadline=None):
    return mock_response(429, {"error": "rate limited"})


async def _openrouter_502(provider, models, body, api_key, deadline=None):
    if provider == "openrouter":
        return mock_response(502, {"error": "bad gateway"})
    return mock_response(200)


# ─── Auth ─────────────────────────────────────────────────────────


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestProxyAuth:
    """Verify auth is enforced."""

    def test_rejects_missing_auth(self, client):
        r = client.post("/v1/chat/completions", json=CHAT_BODY)
        assert r.status_code == 401

    def test_rejects_wrong_token(self, client):
        r = client.post(
            "/v1/chat/completions",
            json=CHAT_BODY,
            headers={"Authorization": "Bearer wrong"},
        )
        assert r.status_code == 401

    @patch("llm._call_provider", side_effect=_all_succeed)
    def test_accepts_valid_token(self, _mock_call, client):
        reset_state()
        r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
        assert r.status_code == 200


# ─── Tier Fallback ───────────────────────────────────────────────


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestProxyTierFallback:
    """Verify the proxy tries tiers in order and falls back on errors."""

    def setup_method(self):
        reset_state()

    @patch("llm._log_tier_event")
    @patch("llm._call_provider", side_effect=_all_succeed)
    def test_all_succeed_returns_a_free_tier(self, mock_call, mock_bg, client):
        """With concurrent dispatch, any available free tier can win the race."""
        r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
        assert r.status_code == 200
        assert r.json()["_clawrange_tier"] in ("openrouter-free", "claude-sub")
        # No error/rate-limit notifications — only tier-change logs are OK
        for call in mock_bg.call_args_list:
            assert "Error" not in call.args[1]
            assert "Rate limited" not in call.args[1]

    @patch("llm._call_provider", side_effect=_openrouter_rate_limited)
    def test_default_routes_to_claude_sub_skipping_openrouter(self, mock_call, client):
        """Default forces claude-sub; openrouter is never tried."""
        r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
        assert r.status_code == 200
        assert r.json()["_clawrange_tier"] == "claude-sub"

    @patch("telegram.notify", new_callable=AsyncMock)
    @patch("llm._check_openrouter_balance", new_callable=AsyncMock)
    @patch("llm._call_provider", side_effect=_all_succeed)
    def test_zero_balance_routes_around_openrouter(
        self, mock_call, mock_balance, mock_tg, client
    ):
        """A zero/negative balance blocks every OpenRouter model (free
        included) with 402s — skip the provider entirely so claude-sub
        carries traffic instead of stalling."""
        import llm

        mock_balance.return_value = -1.28
        llm._notification_last_sent.clear()
        try:
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            assert r.json()["_clawrange_tier"] == "claude-sub"
            providers = [c.args[0] for c in mock_call.call_args_list]
            assert "openrouter" not in providers
        finally:
            llm._notification_last_sent.clear()

    @patch("telegram.notify", new_callable=AsyncMock)
    @patch("llm._check_openrouter_balance", new_callable=AsyncMock)
    @patch("llm._call_provider", side_effect=_all_succeed)
    def test_balance_guard_notify_throttled(
        self, mock_call, mock_balance, mock_tg, client
    ):
        """The skip notice fires at most once per debounce window, not
        once per skipped tier per request."""
        import llm

        mock_balance.return_value = -1.28
        llm._notification_last_sent.clear()
        try:
            for _ in range(2):
                r = client.post(
                    "/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER
                )
                assert r.status_code == 200
            guard_calls = [
                c
                for c in mock_tg.call_args_list
                if "Balance guard" in (c.args[0] if c.args else "")
            ]
            assert len(guard_calls) <= 1
        finally:
            llm._notification_last_sent.clear()

    @patch("llm._call_provider", side_effect=_all_rate_limited)
    def test_all_tiers_exhausted_returns_synthetic(self, mock_call, client):
        """When all tiers are rate limited, return a friendly synthetic response."""
        r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
        assert r.status_code == 200
        content = r.json()["choices"][0]["message"]["content"]
        # The rate-limit reply, not the generic "no tier answered" one: both
        # start with "temporarily on pause".
        assert "rate-limited right now" in content
        assert "no tier answered" not in content

    @patch("llm._call_provider", side_effect=_openrouter_502)
    def test_tier1_500_falls_back(self, mock_call, client):
        r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
        assert r.status_code == 200
        assert r.json()["_clawrange_tier"] == "claude-sub"

    def test_synthetic_response_stripped_from_history(self, client):
        """Synthetic 'on pause' messages in chat history must be stripped so the LLM
        doesn't parrot them back."""
        messages = [
            {"role": "user", "content": "hello"},
            {
                "role": "assistant",
                "content": (
                    "I'm temporarily on pause \u2014 the free API tiers are "
                    "rate-limited "
                    "right now. Send !paid or !claude to use the paid tier, "
                    "or try again later."
                ),
            },
            {"role": "user", "content": "try again"},
        ]
        mock_caller = AsyncMock(return_value=mock_response(200))
        with patch("llm._call_provider", mock_caller):
            r = client.post(
                "/v1/chat/completions",
                json={"messages": messages},
                headers=AUTH_HEADER,
            )
            assert r.status_code == 200
            sent_messages = mock_caller.call_args.args[2]["messages"]
            # 2 user messages (assistant stripped) + trailing system
            # (anti-hallucination)
            assert len(sent_messages) == 3
            assert sent_messages[-1]["role"] == "system"
            assert not any(m["role"] == "assistant" for m in sent_messages)

    def test_hallucinated_tool_calls_stripped_from_history(self, client):
        """Assistant messages with hallucinated <exec> tags must be stripped."""
        messages = [
            {"role": "user", "content": "research some skills"},
            {
                "role": "assistant",
                "content": (
                    'Let me research that.\n<exec command="ls /app/docs/</exec>"'
                ),
            },
            {"role": "user", "content": "try again"},
        ]
        mock_caller = AsyncMock(return_value=mock_response(200))
        with patch("llm._call_provider", mock_caller):
            r = client.post(
                "/v1/chat/completions",
                json={"messages": messages},
                headers=AUTH_HEADER,
            )
            assert r.status_code == 200
            sent_messages = mock_caller.call_args.args[2]["messages"]
            assert len(sent_messages) == 3
            assert sent_messages[-1]["role"] == "system"
            assert not any(m["role"] == "assistant" for m in sent_messages)

    @patch("llm._call_provider")
    def test_reasoning_content_used_when_content_empty(self, mock_call, client):
        """Reasoning models put output in reasoning_content — proxy merges
        it."""
        reasoning_body = {
            "id": "test",
            "object": "chat.completion",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": (
                            "The user said hello, so I should greet them."
                        ),
                    }
                }
            ],
        }
        mock_call.return_value = mock_response(200, reasoning_body)
        r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
        assert r.status_code == 200
        data = r.json()
        content = data["choices"][0]["message"]["content"]
        assert "greet them" in content
        assert "reasoning_content" not in data["choices"][0]["message"]

    @patch("llm._call_provider")
    def test_reasoning_content_used_when_content_null(self, mock_call, client):
        """Some providers return content: null — proxy merges reasoning_content."""
        reasoning_body = {
            "id": "test",
            "object": "chat.completion",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "Analyzing the request carefully.",
                    }
                }
            ],
        }
        mock_call.return_value = mock_response(200, reasoning_body)
        r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
        assert r.status_code == 200
        content = r.json()["choices"][0]["message"]["content"]
        assert "Analyzing" in content

    def test_colon_suffixed_tool_call_xml_is_stripped(self):
        """Free-tier models hallucinate <tool_call:NAME>...</tool_call:NAME>
        when they get OpenAI tool schemas but the upstream doesn't support
        function calling. The closing tag is colon-suffixed too, which the
        original regex missed — so the entire block leaked to the user."""
        from reply_filters import _sanitize_response

        raw = (
            "Let me gather real data before documenting anything.\n\n"
            "<tool_call:paste>\n"
            "<tool_name>web_fetch</tool_name>\n"
            "http://msp-workflows:5678/healthz\n"
            "</tool_call:paste>\n\n"
            "<tool_call:paste>\n"
            "<tool_name>web_fetch</tool_name>\n"
            "http://msp-workflows:5678/tier\n"
            "</tool_call:paste>"
        )
        cleaned = _sanitize_response(raw)
        assert "tool_call" not in cleaned
        assert "msp-workflows" not in cleaned
        assert "Let me gather real data" in cleaned

    def test_colon_suffixed_tool_call_preserves_text_between_blocks(self):
        """The proper fix matches both <tool_call:NAME>...</tool_call:NAME>
        so prose between hallucinated blocks survives. The catch-all
        unclosed-tag fallback alone would nuke everything after the first
        opener — including a second sentence the user actually wants."""
        from reply_filters import _sanitize_response

        raw = (
            "Checking health.\n"
            "<tool_call:paste><tool_name>web_fetch</tool_name>"
            "http://msp-workflows:5678/healthz</tool_call:paste>\n"
            "Now checking balance.\n"
            "<tool_call:paste><tool_name>web_fetch</tool_name>"
            "http://msp-workflows:5678/tier</tool_call:paste>\n"
            "Done."
        )
        cleaned = _sanitize_response(raw)
        assert "Checking health" in cleaned
        assert "Now checking balance" in cleaned
        assert "Done" in cleaned
        assert "tool_call" not in cleaned

    def test_hallucinated_tool_call_response_falls_to_next_tier(self, client):
        """When a tier returns *only* hallucinated <tool_call:NAME> XML
        (the John-117 ops-task failure mode), sanitization empties the
        response and the race must skip to the next tier — not return the
        empty string to the user."""
        hallucinated_body = {
            "id": "test",
            "object": "chat.completion",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": (
                            "<tool_call:paste>\n"
                            "<tool_name>web_fetch</tool_name>\n"
                            "http://msp-workflows:5678/healthz\n"
                            "</tool_call:paste>"
                        ),
                    }
                }
            ],
        }
        clean_body = {
            "id": "test",
            "object": "chat.completion",
            "choices": [
                {"message": {"role": "assistant", "content": "Stack is healthy."}}
            ],
        }

        async def mock_call(provider, models, body, api_key, deadline=None):
            if provider == "openrouter":
                return mock_response(200, hallucinated_body)
            return mock_response(200, clean_body)

        with patch("llm._call_provider", side_effect=mock_call):
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            data = r.json()
            assert data["_clawrange_tier"] == "claude-sub"
            assert "Stack is healthy" in data["choices"][0]["message"]["content"]

    def test_anti_hallucination_injected_even_when_tools_present(self, client):
        """The original gate skipped anti-hallucination when body.tools
        existed, trusting the model to use real function calls. Free-tier
        upstreams fake tool calls instead — the rule must always run, with
        wording adapted to require the OpenAI tool-call format when tools
        are available."""
        mock_caller = AsyncMock(return_value=mock_response(200))
        body_with_tools = {
            "messages": [{"role": "user", "content": "check tier"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "web_fetch",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        }
        with patch("llm._call_provider", mock_caller):
            r = client.post(
                "/v1/chat/completions", json=body_with_tools, headers=AUTH_HEADER
            )
            assert r.status_code == 200
            sent_messages = mock_caller.call_args.args[2]["messages"]
            assert sent_messages[-1]["role"] == "system"
            last = sent_messages[-1]["content"].lower()
            assert "tool_call" in last or "xml" in last or "bracket" in last

    def test_garbled_response_falls_to_next_tier(self, client):
        """If a tier returns garbled (no-space) text, skip it and try next."""
        garbled_body = {
            "id": "test",
            "object": "chat.completion",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": (
                            "Alex,Idon'tseeanyactiveresearchsub-agentsrunningrightnow."
                            "Letmecheckifthere'saresearchdocumentthatwascreated:"
                        ),
                    }
                }
            ],
        }

        async def mock_call(provider, models, body, api_key, deadline=None):
            if provider == "openrouter":
                return mock_response(200, garbled_body)
            return mock_response(200)  # claude-sub returns clean response

        with patch("llm._call_provider", side_effect=mock_call):
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            assert r.json()["_clawrange_tier"] == "claude-sub"


# ─── Body Allowlist ──────────────────────────────────────────────


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestProxyBodyAllowlist:
    """Verify dangerous body fields are stripped."""

    def setup_method(self):
        reset_state()

    def test_strips_dangerous_fields_but_keeps_tools(self, client):
        """Dangerous fields (model override, route) are stripped.
        tools/tool_choice are allowed through for heartbeat tool use."""
        mock_caller = AsyncMock(return_value=mock_response(200))
        with patch("llm._call_provider", mock_caller):
            body = {
                **CHAT_BODY,
                "model": "gpt-4o",
                "tools": [{"type": "function"}],
                "tool_choice": "auto",
                "route": "fallback",
            }
            client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
            call_body = mock_caller.call_args.args[2]
            assert "tools" in call_body  # Allowed — needed for heartbeat
            assert "tool_choice" in call_body  # Allowed
            assert "route" not in call_body  # Stripped — not in allowlist
            assert "model" not in call_body  # Stripped — proxy controls model
            assert "messages" in call_body


# ─── Circuit Breaker ─────────────────────────────────────────────


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestProxyCircuitBreaker:
    """Verify circuit breaker behavior — rate limits trip immediately."""

    def setup_method(self):
        reset_state()

    def test_rate_limit_trips_circuit_immediately(self, client):
        """A single 429 should trip the circuit — no need for 3 failures.

        With concurrent racing, OpenRouter-free still serves when claude-sub is tripped.
        The test verifies claude-sub is NOT retried on subsequent requests."""
        call_count = {"sub": 0}

        async def mock_call(provider, models, body, api_key, deadline=None):
            if provider == "claude-sub":
                call_count["sub"] += 1
                return mock_response(429, {"error": "rate limited"})
            return mock_response(200)

        with patch("llm._call_provider", side_effect=mock_call):
            # First request: claude-sub 429 trips its circuit; openrouter-free serves
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            assert call_count["sub"] == 1

            # Second request: claude-sub skipped (circuit open), openrouter-free serves
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            assert "_clawrange_tier" in r.json()  # real response, not synthetic
            assert call_count["sub"] == 1  # NOT called again

    def test_transient_errors_still_need_threshold(self, client):
        """Non-rate-limit errors should require CIRCUIT_FAILURE_THRESHOLD failures.

        With concurrent racing, OpenRouter-free serves while claude-sub accumulates
        failures. It checks claude-sub is still retried (circuit not yet open)."""
        call_count = {"sub": 0}

        async def mock_call(provider, models, body, api_key, deadline=None):
            if provider == "claude-sub":
                call_count["sub"] += 1
                return mock_response(502, {"error": "bad gateway"})
            return mock_response(200)

        with patch("llm._call_provider", side_effect=mock_call):
            # First request: claude-sub 502 but openrouter-free succeeds
            client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)

            # Second request: claude-sub still tried (below the breaker threshold)
            client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert call_count["sub"] == 2  # Still being called


# ─── Balance Guard ───────────────────────────────────────────────


class TestBalanceGuard:
    """Verify paid tier is blocked when balance is near the $10 floor."""

    def setup_method(self):
        reset_state()

    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"})
    def test_balance_reads_credits_api(self):
        """remaining = total_credits - total_usage, straight from /credits."""
        import asyncio

        import llm

        llm._balance_cache.clear()

        mock_resp = httpx.Response(
            200,
            content=json.dumps(
                {"data": {"total_credits": 28.69, "total_usage": 5.50}}
            ).encode(),
        )
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        try:
            with patch("llm.httpx.AsyncClient", return_value=mock_client):
                result = asyncio.run(llm._check_openrouter_balance())
                assert result == 23.19  # 28.69 - 5.50
                called_url = mock_client.get.call_args[0][0]
                assert called_url.endswith("/api/v1/credits")
        finally:
            llm._balance_cache.clear()


# ─── Tier Command Interception ───────────────────────────────────


@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestTierCommand:
    """Verify /tier command interception returns synthetic response."""

    def test_tier_command_intercepted(self, client):
        for cmd in [
            "/tier",
            "!tier",
            "tier status",
            "claw status",
            "clawstatus",
            "status",
            "status?",
            "what's the status?",
            "what is the status",
            "whats your status",
            "what's your status?",
            "your status",
        ]:
            r = client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": cmd}]},
                headers=AUTH_HEADER,
            )
            assert r.status_code == 200, f"Failed for command: {cmd}"
            content = r.json()["choices"][0]["message"]["content"]
            assert "Tier Status" in content, f"Missing status for command: {cmd}"

    def test_command_with_metadata_prefix(self, client):
        """Status command works even with OpenClaw metadata prefix."""
        msg = (
            'Context (untrusted metadata):\n```json\n{"channel": "telegram"}'
            "\n```\nclaw status"
        )
        r = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": msg}]},
            headers=AUTH_HEADER,
        )
        assert r.status_code == 200
        content = r.json()["choices"][0]["message"]["content"]
        assert "Tier Status" in content

    def test_command_with_unknown_prefix(self, client):
        """Status command matches via last-line fallback even if metadata regex
        fails."""
        msg = "some unrecognized metadata block\nclaw status"
        r = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": msg}]},
            headers=AUTH_HEADER,
        )
        assert r.status_code == 200
        content = r.json()["choices"][0]["message"]["content"]
        assert "Tier Status" in content

    def test_normal_message_not_intercepted(self, client):
        """A normal message should NOT trigger the tier command."""
        r = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hello"}]},
            headers=AUTH_HEADER,
        )
        content = r.json().get("choices", [{}])[0].get("message", {}).get("content", "")
        assert "Tier Status" not in content


@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestHelpCommand:
    """Verify !help command returns full command reference."""

    def test_help_command_intercepted(self, client):
        for cmd in ["!help", "/help", "help", "!commands", "/commands"]:
            r = client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": cmd}]},
                headers=AUTH_HEADER,
            )
            assert r.status_code == 200, f"Failed for command: {cmd}"
            content = r.json()["choices"][0]["message"]["content"]
            assert "ClawRange Command Reference" in content, (
                f"Missing reference for: {cmd}"
            )

    def test_help_includes_all_sections(self, client):
        r = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "!help"}]},
            headers=AUTH_HEADER,
        )
        content = r.json()["choices"][0]["message"]["content"]
        assert "TASK MANAGEMENT" in content
        assert "BRAIN" in content
        assert "SYSTEM STATUS" in content
        assert "BRAIN API" in content
        assert "HEALTH" in content
        # The forms that reach the proxy from Telegram (OpenClaw takes any
        # message starting with "!" as a shell command).
        assert "/task" in content
        # No proxy handler exists for these, so help must not list them.
        assert "!recall" not in content
        assert "!remember" not in content
        assert "/tier" in content
        assert "/brain/search" in content
        assert "PERSONA" in content
        assert "/persona <feedback>" in content
        assert "/persona reflect" in content
        # /learn is an OpenClaw built-in, so help never offers it.
        assert "/learn <" not in content

    def test_help_with_metadata_prefix(self, client):
        msg = "some metadata block\n!help"
        r = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": msg}]},
            headers=AUTH_HEADER,
        )
        content = r.json()["choices"][0]["message"]["content"]
        assert "ClawRange Command Reference" in content


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestAutoRetry:
    """Verify proxy auto-retries when rate limit has a short reset window."""

    def setup_method(self):
        reset_state()

    @patch("llm_proxy.asyncio.sleep", new_callable=AsyncMock)
    def test_auto_retries_on_short_rate_limit(self, mock_sleep, client):
        """When ALL free tiers 429 with short reset, proxy waits and retries."""
        attempt = {"n": 0}

        async def mock_call(provider, models, body, api_key, deadline=None):
            attempt["n"] += 1
            if attempt["n"] <= 2:
                # First pass: all tiers rate-limited with 5s reset
                return mock_response(
                    429, {"error": "rate limited"}, headers={"retry-after": "5"}
                )
            # Retry pass: succeed
            return mock_response(200)

        with patch("llm._call_provider", side_effect=mock_call):
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            assert "_clawrange_tier" in r.json()  # real response, not synthetic
            mock_sleep.assert_awaited_once_with(5)

    def test_no_retry_when_reset_too_long(self, client):
        """When reset time exceeds MAX_AUTO_RETRY_WAIT, return synthetic immediately."""

        async def mock_call(provider, models, body, api_key, deadline=None):
            return mock_response(
                429,
                {"error": {"message": "exceeded daily free limit"}},
            )

        with patch("llm._call_provider", side_effect=mock_call):
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            content = r.json()["choices"][0]["message"]["content"]
            assert "rate-limited right now" in content
            assert "no tier answered" not in content

    @patch("llm_proxy.asyncio.sleep", new_callable=AsyncMock)
    def test_retry_fails_returns_synthetic(self, mock_sleep, client):
        """If retry also fails, return synthetic response (no infinite loop)."""

        async def mock_call(provider, models, body, api_key, deadline=None):
            # Always 429 — both attempts fail
            return mock_response(
                429, {"error": "rate limited"}, headers={"retry-after": "5"}
            )

        with patch("llm._call_provider", side_effect=mock_call):
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            content = r.json()["choices"][0]["message"]["content"]
            assert "rate-limited right now" in content
            assert "no tier answered" not in content
            # Sleep should be called once (first attempt retries, second doesn't)
            mock_sleep.assert_awaited_once()


# ─── Concurrent Dispatch + Request Deadline ─────────────────────


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestConcurrentDispatch:
    """Verify tiers are raced concurrently and deadline caps total time."""

    def setup_method(self):
        reset_state()

    def test_slow_tier_loses_to_fast_tier(self, client):
        """When one tier is slow and another is fast, the fast one wins."""
        import asyncio

        async def mock_call(provider, models, body, api_key, deadline=None):
            if provider == "openrouter":
                await asyncio.sleep(5)  # slow
                return mock_response(200)
            return mock_response(200)  # claude-sub is fast

        with patch("llm._call_provider", side_effect=mock_call):
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            assert r.json()["_clawrange_tier"] == "claude-sub"

    def test_request_deadline_returns_synthetic(self, client):
        """When all tiers exceed the request deadline, return a timeout response."""
        import asyncio

        original_deadline = __import__("llm_proxy").REQUEST_DEADLINE

        async def mock_call(provider, models, body, api_key, deadline=None):
            await asyncio.sleep(10)  # both tiers slow
            return mock_response(200)

        try:
            # Set a very short deadline for the test
            __import__("llm_proxy").REQUEST_DEADLINE = 0.5
            with patch("llm._call_provider", side_effect=mock_call):
                r = client.post(
                    "/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER
                )
                assert r.status_code == 200
                content = r.json()["choices"][0]["message"]["content"]
                assert "took too long" in content
        finally:
            __import__("llm_proxy").REQUEST_DEADLINE = original_deadline

    def test_one_tier_fails_other_succeeds(self, client):
        """When one tier errors and another succeeds, the success wins."""

        async def mock_call(provider, models, body, api_key, deadline=None):
            if provider == "openrouter":
                return mock_response(502, {"error": "bad gateway"})
            return mock_response(200)

        with patch("llm._call_provider", side_effect=mock_call):
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            assert r.json()["_clawrange_tier"] == "claude-sub"


# ─── Response Sanitization ───────────────────────────────────────


class TestNonAnswerDetection:
    """Verify agent-hallucination / deferral responses are caught.

    Detection uses phrase-counting: 3+ deferral phrases in a short
    response = non-answer, regardless of exact wording.
    """

    def test_detects_startup_sequence(self):
        from reply_filters import _is_non_answer

        assert _is_non_answer(
            "Let me do my full startup sequence first, then research this properly."
        )

    def test_detects_startup_properly(self):
        from reply_filters import _is_non_answer

        assert _is_non_answer(
            "Let me do my startup properly and then give you a thorough answer."
        )

    def test_detects_read_files_and_context(self):
        from reply_filters import _is_non_answer

        assert _is_non_answer(
            "I'll complete my startup sequence first, then address your excellent "
            "question about enhancing our setup with Socratic learning methods. "
            "Let me read the required files to understand my context."
        )

    def test_detects_catch_up_on_context(self):
        from reply_filters import _is_non_answer

        assert _is_non_answer(
            "Hey Alex — I see you've been waiting on this. Let me do this right.\n\n"
            "First, let me catch up on my context, then I'll research what's "
            "available and give you a real answer."
        )

    def test_detects_initializing(self):
        from reply_filters import _is_non_answer

        assert _is_non_answer("I'll initialize first, then give you a thorough answer.")

    def test_detects_research_deferral(self):
        from reply_filters import _is_non_answer

        assert _is_non_answer(
            "I need to research this first, then I'll give you a real answer."
        )

    @pytest.mark.parametrize(
        "text",
        [
            "First, restart the router, then wait two minutes. Let me know if it "
            "still drops.",
            "Preheat the oven to 400F first, then roast for 25 minutes. Prepare "
            "the sauce while it cooks.",
            "Yes. First run `make start`, then check the config. Let me know how "
            "it goes!",
            "I'll keep that in context. First pick is the N100 box, then the Pi 5.",
            "Load the config, read the log carefully, then start with the router.",
        ],
    )
    def test_passes_short_instructions(self, text):
        assert not reply_filters._is_non_answer(text)

    def test_detects_a_promise_with_a_curly_apostrophe(self):
        text = "I\u2019ll gather the context and research this properly."
        assert reply_filters._is_non_answer(text)

    def test_passes_normal_response(self):
        from reply_filters import _is_non_answer

        assert not _is_non_answer(
            "We carry Jessup and Titanium brand manufactured homes. "
            "Want me to set up a time for you to come see what's on the lot?"
        )

    def test_passes_connect_with_team(self):
        """'Let me connect you' is exempted by the customer-action check."""
        from reply_filters import _is_non_answer

        assert not _is_non_answer(
            "Let me connect you with our finance team to go over the details."
        )

    def test_passes_reach_out(self):
        from reply_filters import _is_non_answer

        assert not _is_non_answer(
            "Let me have someone reach out to you first, then we can go from there."
        )

    def test_passes_long_response(self):
        from reply_filters import _is_non_answer

        text = "A" * 301
        assert not _is_non_answer(text)

    def test_passes_short_greeting(self):
        from reply_filters import _is_non_answer

        assert not _is_non_answer("Hey there! How can I help you today?")

    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    def test_non_answer_falls_to_next_tier(self, client):
        """If one tier returns a deferral, the other tier's response wins."""
        reset_state()

        async def mock_call(provider, models, body, api_key, deadline=None):
            if provider == "openrouter":
                return mock_response(
                    200,
                    {
                        "id": "test",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": (
                                        "Let me do my full startup sequence first."
                                    ),
                                }
                            }
                        ],
                    },
                )
            return mock_response(200)

        with patch("llm._call_provider", side_effect=mock_call):
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
            assert r.status_code == 200
            assert r.json()["_clawrange_tier"] == "claude-sub"


class TestResponseSanitization:
    """Verify hallucinated tool-call blocks are stripped from responses."""

    def test_strips_closed_tool_blocks(self):
        from reply_filters import _sanitize_response

        text = (
            "Let me try searching.\n"
            "[[web_search\n[query]\n8 pillars of wellness\n[/query]\n]]\n"
            "Here is what I found."
        )
        result = _sanitize_response(text)
        assert "[[web_search" not in result
        assert "[query]" not in result
        assert "Here is what I found." in result

    def test_strips_unclosed_tool_blocks(self):
        from reply_filters import _sanitize_response

        text = (
            "Starting now.\n[[exec]\n[command]\ntimeout 30 curl example.com\n[/command]"
        )
        result = _sanitize_response(text)
        assert "[[exec" not in result
        assert "[command]" not in result
        assert "Starting now." in result

    def test_strips_write_blocks_with_content(self):
        from reply_filters import _sanitize_response

        text = (
            "I'll save this.\n"
            "[[write]\n[filename]\n/tmp/test.md\n[/filename]\n"
            "[content]\n# Hello\nWorld\n[/content]\n"
            "Done saving."
        )
        result = _sanitize_response(text)
        assert "[[write" not in result
        assert "/tmp/test.md" not in result
        assert "Done saving." in result

    def test_preserves_normal_text(self):
        from reply_filters import _sanitize_response

        text = "We carry Jessup and Titanium brand manufactured homes."
        assert _sanitize_response(text) == text

    def test_strips_cron_blocks(self):
        from reply_filters import _sanitize_response

        text = "Checking cron.\n[[cron\n[action=list]\n[/cron]]\nAll set."
        result = _sanitize_response(text)
        assert "[[cron" not in result
        assert "All set." in result

    def test_detects_garbled_glm_output(self):
        from reply_filters import _is_garbled

        garbled = (
            "Alex,Idon'tseeanyactiveresearchsub-agentsrunningrightnow."
            "Letmecheckifthere'saresearchdocumentthatwascreated:"
        )
        assert _is_garbled(garbled) is True

    def test_normal_text_not_garbled(self):
        from reply_filters import _is_garbled

        normal = "Alex, I don't see any active research sub-agents running right now."
        assert _is_garbled(normal) is False

    def test_short_text_not_garbled(self):
        from reply_filters import _is_garbled

        assert _is_garbled("OK") is False
        assert _is_garbled("NoSpacesHere") is False  # too short to flag

    def test_strips_subagents_xml_tags(self):
        from reply_filters import _sanitize_response

        text = 'Checking.\n<subagents action="list"></subagents>\nDone.'
        result = _sanitize_response(text)
        assert "<subagents" not in result
        assert "Checking." in result
        assert "Done." in result

    def test_strips_subagent_bracket_blocks(self):
        from reply_filters import _sanitize_response

        text = "Here.\n[[subagents\n[action=list]\n]]\nOK."
        result = _sanitize_response(text)
        assert "[[subagents" not in result
        assert "OK." in result

    def test_strips_malformed_exec_tag(self):
        from reply_filters import _sanitize_response

        text = 'Let me research that.\n<exec command="ls /app/docs/</exec>"'
        result = _sanitize_response(text)
        assert "<exec" not in result
        assert "Let me research that." in result

    def test_strips_unclosed_xml_exec_tag(self):
        from reply_filters import _sanitize_response

        text = 'Here.\n<exec command="cat /etc/passwd">\noutput line'
        result = _sanitize_response(text)
        assert "<exec" not in result
        assert "Here." in result

    def test_collapses_excessive_newlines(self):
        from reply_filters import _sanitize_response

        text = "Before.\n\n\n\n\nAfter."
        result = _sanitize_response(text)
        assert "\n\n\n" not in result
        assert "Before.\n\nAfter." == result

    def test_strips_session_status_tags(self):
        from reply_filters import _sanitize_response

        text = "Hello.<session_status></session_status> How are you?"
        result = _sanitize_response(text)
        assert "<session_status>" not in result
        assert "Hello." in result
        assert "How are you?" in result

    def test_strips_session_status_with_content(self):
        from reply_filters import _sanitize_response

        text = "Hi.<session_status>idle</session_status> What can I help with?"
        result = _sanitize_response(text)
        assert "<session_status>" not in result
        assert "idle" not in result
        assert "Hi." in result

    def test_strips_thinking_tags(self):
        from reply_filters import _sanitize_response

        text = "Sure.<thinking>I should check the CRM.</thinking> Let me look that up."
        result = _sanitize_response(text)
        assert "<thinking>" not in result
        assert "Let me look that up." in result


# ─── SSE Wrapping (streaming fallback) ──────────────────────────


class TestWrapJsonAsSse:
    """Verify non-streaming JSON gets re-wrapped as valid SSE for streaming clients."""

    def test_produces_valid_sse_chunks(self):
        from llm_proxy import _wrap_json_as_sse

        json_resp = JSONResponse(
            content={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "model": "glm-5.1",
                "choices": [
                    {"message": {"role": "assistant", "content": "Hello world"}}
                ],
                "_clawrange_tier": "claude-sub",
            }
        )
        sse_resp = _wrap_json_as_sse(json_resp)
        assert sse_resp.media_type == "text/event-stream"

        # Collect all SSE lines
        import asyncio

        async def _collect():
            chunks = []
            async for chunk in sse_resp.body_iterator:
                chunks.append(chunk)
            return chunks

        chunks = asyncio.run(_collect())
        raw = "".join(chunks)

        # Must end with [DONE]
        assert "data: [DONE]" in raw

        # Parse data lines
        data_lines = [
            ln
            for ln in raw.split("\n")
            if ln.startswith("data: ") and "[DONE]" not in ln
        ]
        assert (
            len(data_lines) >= 3
        )  # role chunk + at least 1 content chunk + stop chunk

        # First chunk: role only, no content
        first = json.loads(data_lines[0].removeprefix("data: "))
        assert first["object"] == "chat.completion.chunk"
        assert first["choices"][0]["delta"] == {"role": "assistant"}

        # Content chunks reconstruct the original text
        content_parts = []
        for line in data_lines[1:]:
            parsed = json.loads(line.removeprefix("data: "))
            delta = parsed["choices"][0]["delta"]
            if "content" in delta:
                content_parts.append(delta["content"])
        assert "".join(content_parts) == "Hello world"

        # Last data chunk has finish_reason
        last = json.loads(data_lines[-1].removeprefix("data: "))
        assert last["choices"][0]["finish_reason"] == "stop"

    def test_tier_tag_preserved(self):
        from llm_proxy import _wrap_json_as_sse

        json_resp = JSONResponse(
            content={
                "id": "test",
                "object": "chat.completion",
                "model": "glm-5.1",
                "choices": [{"message": {"role": "assistant", "content": "hi"}}],
                "_clawrange_tier": "claude-sub",
            }
        )
        sse_resp = _wrap_json_as_sse(json_resp)

        import asyncio

        async def _collect():
            return "".join([c async for c in sse_resp.body_iterator])

        raw = asyncio.run(_collect())
        first_data = json.loads(raw.split("\n")[0].removeprefix("data: "))
        assert first_data["_clawrange_tier"] == "claude-sub"


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestStreamingReturnsSSE:
    """Verify that stream=true requests return SSE via non-streaming + re-wrap."""

    def setup_method(self):
        reset_state()

    @patch("llm._call_provider", side_effect=_all_succeed)
    def test_stream_request_returns_sse(self, _mock_call, client):
        """A stream=true request should return text/event-stream with valid SSE."""
        r = client.post(
            "/v1/chat/completions",
            json={**CHAT_BODY, "stream": True},
            headers=AUTH_HEADER,
        )
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert "data: [DONE]" in r.text

    @patch("llm._call_provider", side_effect=_all_succeed)
    def test_non_stream_request_returns_json(self, _mock_call, client):
        """A stream=false request should return regular JSON."""
        r = client.post(
            "/v1/chat/completions",
            json=CHAT_BODY,
            headers=AUTH_HEADER,
        )
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/json")
        assert "choices" in r.json()

    def test_stream_sanitizes_garbled_and_tool_tags(self, client):
        """Streaming requests get full sanitization (garbled + tool tag removal)."""
        garbled_tool_body = {
            "id": "test",
            "object": "chat.completion",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Letmecheckifthere'saspecificresearch"
                        "documentthatwascreated:"
                        "<read><path>/home/node/test.md</path></read>",
                    }
                }
            ],
        }

        async def mock_call(provider, models, body, api_key, deadline=None):
            if provider == "openrouter":
                return mock_response(200, garbled_tool_body)
            return mock_response(200)  # claude-sub returns clean

        with patch("llm._call_provider", side_effect=mock_call):
            r = client.post(
                "/v1/chat/completions",
                json={**CHAT_BODY, "stream": True},
                headers=AUTH_HEADER,
            )
            assert r.status_code == 200
            # Garbled openrouter response was skipped → claude-sub used
            assert "<read>" not in r.text
            assert "data: [DONE]" in r.text


# ─── Telegram ────────────────────────────────────────────────────


class TestTelegramNotify:
    """Basic tests for the Telegram notification module."""

    def test_notify_disabled_without_env(self):
        import asyncio

        original_token = telegram.BOT_TOKEN
        telegram.BOT_TOKEN = ""
        try:
            result = asyncio.run(telegram.notify("test"))
            assert result is False
        finally:
            telegram.BOT_TOKEN = original_token


# ─── Tier Hint Detection ─────────────────────────────────────────


class TestDetectTierHint:
    """Unit tests for _detect_tier_hint() keyword routing."""

    def test_paid_keyword(self):
        from llm_proxy import _detect_tier_hint

        msgs = [{"role": "user", "content": "!paid tell me about homes"}]
        assert _detect_tier_hint(msgs) == "openrouter-paid"

    def test_claude_keyword(self):
        from llm_proxy import _detect_tier_hint

        msgs = [{"role": "user", "content": "!claude what models do you carry?"}]
        assert _detect_tier_hint(msgs) == "openrouter-paid"

    def test_sub_keyword(self):
        from llm_proxy import _detect_tier_hint

        msgs = [{"role": "user", "content": "!sub hello"}]
        assert _detect_tier_hint(msgs) == "claude-sub"

    def test_retired_zai_keywords_no_longer_route(self):
        """Z.AI is gone: its old hints fall through to the normal race."""
        from llm_proxy import _detect_tier_hint

        for word in ("!z.ai", "!zai", "!glm", "!zhipu", "!bigmodel"):
            msgs = [{"role": "user", "content": f"{word} hello"}]
            assert _detect_tier_hint(msgs) is None, word

    def test_subscription_keyword(self):
        from llm_proxy import _detect_tier_hint

        msgs = [{"role": "user", "content": "!subscription research this"}]
        assert _detect_tier_hint(msgs) == "claude-sub"

    def test_no_bang_prefix_no_match(self):
        """Plain 'paid' without ! should NOT trigger routing."""
        from llm_proxy import _detect_tier_hint

        msgs = [{"role": "user", "content": "I already paid for this"}]
        assert _detect_tier_hint(msgs) is None

    def test_empty_messages(self):
        from llm_proxy import _detect_tier_hint

        assert _detect_tier_hint([]) is None

    def test_only_assistant_messages(self):
        from llm_proxy import _detect_tier_hint

        msgs = [{"role": "assistant", "content": "!paid"}]
        assert _detect_tier_hint(msgs) is None

    def test_uses_last_user_message_only(self):
        from llm_proxy import _detect_tier_hint

        msgs = [
            {"role": "user", "content": "!paid first"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "hello"},
        ]
        assert _detect_tier_hint(msgs) is None

    def test_list_content_format(self):
        """Vision-style messages with list content should be parsed."""
        from llm_proxy import _detect_tier_hint

        msgs = [
            {
                "role": "user",
                "content": [{"type": "text", "text": "!paid describe this image"}],
            }
        ]
        assert _detect_tier_hint(msgs) == "openrouter-paid"

    def test_metadata_block_stripped(self):
        """Sender metadata containing keywords should not trigger routing."""
        from llm_proxy import _detect_tier_hint

        msgs = [
            {
                "role": "user",
                "content": (
                    'sender (untrusted metadata):\n```json\n{"name":"paid"}\n```\n'
                    "what homes do you carry?"
                ),
            }
        ]
        assert _detect_tier_hint(msgs) is None


# ─── _get_last_user_message() ────────────────────────────────────


class TestGetLastUserMessage:
    """Unit tests for _get_last_user_message() with edge cases."""

    # OpenClaw 2026.8+ appends a runtime-context user message after the real
    # one and prefixes the text with a timestamp envelope (captured shapes).
    RUNTIME_CONTEXT = (
        "OpenClaw runtime context:\n## Interrupted inputs\nnone in the latest "
        "retained-input page\n\n## Temporal Context\nCurrent date: 2026-11-15"
        "\nTime zone: UTC\nEnd OpenClaw runtime context."
    )

    def test_skips_trailing_openclaw_runtime_context(self):
        from llm_proxy import _get_last_user_message

        msgs = [
            {"role": "user", "content": "!help"},
            {"role": "user", "content": self.RUNTIME_CONTEXT},
        ]
        assert _get_last_user_message(msgs) == "!help"

    def test_strips_timestamp_envelope(self):
        from llm_proxy import _get_last_user_message

        msgs = [{"role": "user", "content": "[Sun 2026-11-15 22:21 UTC] !help"}]
        assert _get_last_user_message(msgs) == "!help"

    # How OpenClaw 2026.11.6 presents an automation job's message (logged
    # verbatim from the live proxy after the 2026.11.3 -> 2026.11.6 upgrade).
    def test_strips_automation_job_tag(self):
        """GIVEN a heartbeat sent by an OpenClaw automation job
        WHEN the proxy extracts the last user message
        THEN the leading [cron:<id> <name>] tag is gone and the marker leads."""
        from llm_proxy import _get_last_user_message

        msgs = [{"role": "user", "content": CRON_TAGGED_HEARTBEAT}]
        extracted = _get_last_user_message(msgs)
        assert extracted.startswith("ClawRange heartbeat:")
        assert heartbeat._is_heartbeat(extracted)

    def test_strips_automation_tag_after_timestamp_envelope(self):
        """GIVEN a job tag behind a timestamp envelope
        THEN both are stripped."""
        from llm_proxy import _get_last_user_message

        msgs = [
            {
                "role": "user",
                "content": "[Sat 2026-11-21 22:30 UTC] [cron:abc-123 nightly] !help",
            }
        ]
        assert _get_last_user_message(msgs) == "!help"

    def test_ordinary_bracketed_text_is_kept(self):
        """GIVEN a user message that merely starts with brackets
        THEN it is not mistaken for a job tag."""
        from llm_proxy import _get_last_user_message

        for text in ("[note] call Dana", "[cron] what is cron?", "[cron:] hi"):
            msgs = [{"role": "user", "content": text}]
            assert _get_last_user_message(msgs) == text

    def test_heartbeat_prompt_survives_runtime_context(self):
        from llm_proxy import _get_last_user_message

        msgs = [
            {"role": "user", "content": "ClawRange heartbeat: run the checks. ..."},
            {"role": "user", "content": self.RUNTIME_CONTEXT},
        ]
        assert heartbeat._is_heartbeat(_get_last_user_message(msgs))

    def test_strips_first_turn_runtime_line(self):
        # The first turn of a fresh session carries a runtime summary line.
        from llm_proxy import _get_last_user_message

        msgs = [
            {
                "role": "user",
                "content": "!tasks\n\nRuntime: agent=max | session=agent:max:main"
                " | host=abc | os=linux | node=v24.22.1",
            }
        ]
        assert _get_last_user_message(msgs) == "!tasks"

    def test_tier_hint_ignores_runtime_context(self):
        from llm_proxy import _detect_tier_hint

        msgs = [
            {"role": "user", "content": "!paid summarise this"},
            {"role": "user", "content": self.RUNTIME_CONTEXT},
        ]
        assert _detect_tier_hint(msgs) == "openrouter-paid"

    def test_simple_text(self):
        from llm_proxy import _get_last_user_message

        msgs = [{"role": "user", "content": "hello world"}]
        assert _get_last_user_message(msgs) == "hello world"

    def test_list_content(self):
        from llm_proxy import _get_last_user_message

        msgs = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {"type": "image_url", "url": "http://example.com/img.png"},
                ],
            }
        ]
        assert _get_last_user_message(msgs) == "describe"

    def test_strips_metadata_prefix(self):
        from llm_proxy import _get_last_user_message

        msgs = [
            {
                "role": "user",
                "content": (
                    'sender (untrusted metadata):\n```json\n{"id":"123"}\n```\n'
                    "actual question"
                ),
            }
        ]
        assert _get_last_user_message(msgs) == "actual question"

    def test_empty_messages(self):
        from llm_proxy import _get_last_user_message

        assert _get_last_user_message([]) == ""

    def test_non_string_content(self):
        from llm_proxy import _get_last_user_message

        msgs = [{"role": "user", "content": 42}]
        assert _get_last_user_message(msgs) == ""

    def test_skips_assistant_messages(self):
        from llm_proxy import _get_last_user_message

        msgs = [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "reply"},
            {"role": "user", "content": "second"},
        ]
        assert _get_last_user_message(msgs) == "second"


# ─── Sanitization Combos ─────────────────────────────────────────


class TestSanitizationCombos:
    """Test _sanitize_response with multiple hallucination types in one string."""

    def test_tool_block_plus_xml_tag(self):
        from reply_filters import _sanitize_response

        text = (
            "Here's my answer.\n"
            "[[exec]]ls /app[[/exec]]\n"
            '<read path="/etc/passwd">contents</read>\n'
            "Hope that helps!"
        )
        result = _sanitize_response(text)
        assert "[[exec]]" not in result
        assert "<read" not in result
        assert "Here's my answer." in result
        assert "Hope that helps!" in result

    def test_thinking_plus_session_status(self):
        from reply_filters import _sanitize_response

        text = (
            "<thinking>I need to analyze this carefully.</thinking>\n"
            "<session_status>active</session_status>\n"
            "The answer is 42."
        )
        result = _sanitize_response(text)
        assert "<thinking>" not in result
        assert "<session_status>" not in result
        assert "The answer is 42." in result

    def test_unclosed_block_at_end(self):
        from reply_filters import _sanitize_response

        text = "Let me check.\n[[write]]file.txt\nsome content"
        result = _sanitize_response(text)
        assert "[[write]]" not in result
        assert "Let me check." in result

    def test_self_closing_xml_tag_strips_to_end(self):
        """Unclosed tag regex is greedy — strips from <exec to end of string.
        This is intentional: anything after a hallucinated tag is suspect."""
        from reply_filters import _sanitize_response

        text = 'I found the file. <exec command="cat /etc/hosts"/> Done.'
        result = _sanitize_response(text)
        assert "<exec" not in result
        assert "I found the file." in result

    def test_excessive_newlines_collapsed(self):
        from reply_filters import _sanitize_response

        text = "Before.\n\n\n\n\n\nAfter."
        result = _sanitize_response(text)
        assert "\n\n\n" not in result
        assert "Before.\n\nAfter." == result


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestAntiHallucinationTrailer:
    """Trailing system message must steer the model away from fake tool syntax."""

    def setup_method(self):
        reset_state()

    @patch("llm._call_provider", side_effect=_all_succeed)
    def test_trailing_message_blocks_fake_tool_syntax(self, mock_call, client):
        """
        GIVEN a chat request without tool schemas
        WHEN the proxy forwards the request
        THEN a trailing system message is appended that blocks fabricated
             XML/bracket/tool_call output WITHOUT denying real capabilities
             (regression guard for commit 2fa753c).
        """
        r = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hello"}]},
            headers=AUTH_HEADER,
        )
        assert r.status_code == 200
        sent_messages = mock_call.call_args.args[2]["messages"]
        trailer = sent_messages[-1]
        assert trailer["role"] == "system"
        content = trailer["content"]
        # Current wording — assert the steering language is present.
        assert "XML tags" in content
        assert "bracket syntax" in content
        assert "tool_call" in content
        # Regression guard: the old "you have zero tools" wording is gone.
        assert "zero tools" not in content.lower()

    @pytest.mark.parametrize("tools", [False, True])
    @patch("llm._call_provider", side_effect=_all_succeed)
    def test_trailer_carries_registry_command_hints(self, mock_call, client, tools):
        """
        GIVEN "add these todos" sent as chat, not as /todo
        WHEN it reaches the model
        THEN the trailer says the model cannot add items and names /todo,
             so it points the owner at the command instead of faking one
             (seen live 2026-11-26: it posted "/todo add ..." text itself).
        """
        body = {"messages": [{"role": "user", "content": "add these todos: a, b"}]}
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": "noop"}}]
        r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert r.status_code == 200
        content = mock_call.call_args.args[2]["messages"][-1]["content"]
        assert "/todo" in content and "cannot" in content
        # TR-024: the model learns where granted files are and how to ask.
        assert "granted/INDEX.md" in content and "make grant" in content

    @patch("llm._call_provider", side_effect=_all_succeed)
    def test_trailing_message_present_with_tools_demands_openai_format(
        self, mock_call, client
    ):
        """
        GIVEN a chat request that includes a tools schema
        WHEN the proxy forwards the request
        THEN the trailer IS appended with wording that requires the OpenAI
             tool_call format and forbids XML/bracket alternatives. Free-tier
             upstream models often get tool schemas they don't actually
             support and improvise <tool_call:NAME> XML — the rule must
             always run, with wording adapted to the tools-present case.
        """
        body = {
            "messages": [{"role": "user", "content": "do work"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "noop",
                        "description": "no-op",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        }
        r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert r.status_code == 200
        sent_messages = mock_call.call_args.args[2]["messages"]
        trailer = sent_messages[-1]
        assert trailer["role"] == "system"
        content = trailer["content"]
        # Demands real OpenAI tool_call format
        assert "tool_call" in content.lower()
        # Explicitly forbids XML/bracket alternatives
        assert "xml" in content.lower() or "bracket" in content.lower()


# ─── Embeddings (OpenRouter, for bearer-token clients) ────────────

EMBED_BODY = {"input": "remember this", "model": "text-embedding-3-small"}


FAKE_EMBED_RESPONSE = {
    "object": "list",
    "model": "embedding-3",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
    "usage": {"prompt_tokens": 3, "total_tokens": 3},
}


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestEmbeddings:
    """/v1/embeddings serves bearer-token clients through OpenRouter (a GLM Coding
    Plan Z.AI key cannot embed: error 1211). The configured model is always
    used, so every stored vector is comparable."""

    def test_rejects_missing_auth(self, client):
        r = client.post("/v1/embeddings", json=EMBED_BODY)
        assert r.status_code == 401

    def test_missing_input_returns_400(self, client):
        r = client.post("/v1/embeddings", json={"model": "x"}, headers=AUTH_HEADER)
        assert r.status_code == 400

    @patch("embeddings.request", new_callable=AsyncMock)
    def test_returns_embeddings_via_openrouter(self, mock_req, client):
        mock_req.return_value = mock_response(200, FAKE_EMBED_RESPONSE)
        r = client.post("/v1/embeddings", json=EMBED_BODY, headers=AUTH_HEADER)
        assert r.status_code == 200
        assert r.json()["data"][0]["embedding"] == [0.1, 0.2, 0.3]
        inputs, cfg = mock_req.call_args.args
        # Whatever model the caller names, the configured one is used, keyed
        # with OPENROUTER_API_KEY.
        assert cfg.model == "openai/text-embedding-3-small"
        assert cfg.api_key == "test-key"
        assert inputs == [EMBED_BODY["input"]] or inputs == EMBED_BODY["input"]

    def test_missing_key_returns_503(self, client):
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": ""}, clear=False):
            r = client.post("/v1/embeddings", json=EMBED_BODY, headers=AUTH_HEADER)
        assert r.status_code == 503

    @patch("embeddings.request", new_callable=AsyncMock)
    def test_upstream_non_200_maps_to_same_status(self, mock_req, client):
        """Upstream errors must surface as errors, never as HTTP 200 bodies
        that a client would ingest as embeddings."""
        mock_req.return_value = mock_response(429, {"error": "rate limited"})
        r = client.post("/v1/embeddings", json=EMBED_BODY, headers=AUTH_HEADER)
        assert r.status_code == 429
        assert "429" in r.json()["detail"]

    @pytest.mark.parametrize("status", [401, 403])
    @patch("embeddings.request", new_callable=AsyncMock)
    def test_our_rejected_key_is_not_the_callers_401(self, mock_req, client, status):
        mock_req.return_value = mock_response(status, {"error": "bad key"})
        r = client.post("/v1/embeddings", json=EMBED_BODY, headers=AUTH_HEADER)
        assert r.status_code == 502
        assert str(status) in r.json()["detail"]

    @patch("embeddings.request", new_callable=AsyncMock)
    def test_a_reply_that_is_not_json_is_502(self, mock_req, client):
        mock_req.return_value = httpx.Response(200, text="<html>")
        r = client.post("/v1/embeddings", json=EMBED_BODY, headers=AUTH_HEADER)
        assert r.status_code == 502
        assert "not JSON" in r.json()["detail"]

    @patch("embeddings.request", new_callable=AsyncMock)
    def test_upstream_transport_error_is_502(self, mock_req, client):
        mock_req.side_effect = httpx.ConnectError("boom")
        r = client.post("/v1/embeddings", json=EMBED_BODY, headers=AUTH_HEADER)
        assert r.status_code == 502

    @patch("embeddings.request", new_callable=AsyncMock)
    def test_transport_error_without_a_message_names_its_type(self, mock_req, client):
        mock_req.side_effect = httpx.ConnectError("")
        r = client.post("/v1/embeddings", json=EMBED_BODY, headers=AUTH_HEADER)
        assert r.json()["detail"] == "embeddings upstream error: ConnectError"


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestPersonaCommand:
    def test_persona_feedback_intercepted(self, client):
        body = {
            "messages": [
                {"role": "user", "content": "!persona lead with the recommendation"}
            ]
        }
        with patch("persona_learning.propose", return_value={"id": "ab12"}) as m:
            r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert r.status_code == 200
        assert m.called
        content = r.json()["choices"][0]["message"]["content"].lower()
        assert "draft" in content or "queued" in content

    def test_persona_command_case_insensitive(self, client):
        body = {
            "messages": [
                {"role": "user", "content": "!Persona Lead with THE recommendation"}
            ]
        }
        with patch("persona_learning.propose", return_value={"id": "cd34"}) as m:
            r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert r.status_code == 200
        assert m.called
        # the proposed content must preserve original casing of the args
        assert "Lead with THE recommendation" in m.call_args.args[4]

    def test_learn_alias_intercepted(self, client):
        """Spec §6: !learn <feedback> is an alias for !persona <feedback>."""
        body = {"messages": [{"role": "user", "content": "!learn keep answers short"}]}
        with patch("persona_learning.propose", return_value={"id": "ef56"}) as m:
            r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert r.status_code == 200
        assert m.called
        assert "keep answers short" in m.call_args.args[4]

    # The default-target check (N1) moved to test_fix_proxy.py, where it runs
    # against a real learning row instead of a helper signature.

    def test_persona_propose_failure_degrades_gracefully(self, client):
        """N2: a rejected proposal yields a friendly synthetic response,
        not a raw 500 to Telegram."""
        body = {"messages": [{"role": "user", "content": "!persona be brief"}]}
        with patch("persona_learning.propose", side_effect=ValueError("too long")):
            r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert r.status_code == 200
        content = r.json()["choices"][0]["message"]["content"].lower()
        assert "not queued" in content and "too long" in content

    def test_persona_reflect_failure_degrades_gracefully(self, client):
        body = {"messages": [{"role": "user", "content": "!persona reflect"}]}
        with patch("persona_api._run_reflection", side_effect=RuntimeError("down")):
            r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert r.status_code == 200
        content = r.json()["choices"][0]["message"]["content"].lower()
        assert "failed" in content


# ─── Review-finding regressions ──────────────────────────────────


def _collect_sse(sse_resp) -> list[dict]:
    async def _run():
        return [c async for c in sse_resp.body_iterator]

    raw = "".join(asyncio.run(_run()))
    return [
        json.loads(ln.removeprefix("data: "))
        for ln in raw.split("\n")
        if ln.startswith("data: ") and "[DONE]" not in ln
    ]


class TestStreamToolCalls:
    def test_null_content_tool_calls_stream(self):
        calls = [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "exec", "arguments": '{"a": 1}'},
            },
            {
                "id": "call_2",
                "type": "function",
                "function": {"name": "read", "arguments": "{}"},
            },
        ]
        resp = JSONResponse(
            content={
                "id": "x",
                "model": "m",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": calls,
                        }
                    }
                ],
            }
        )
        chunks = _collect_sse(llm_proxy._wrap_json_as_sse(resp))
        tool_chunks = [c for c in chunks if c["choices"][0]["delta"].get("tool_calls")]
        assert tool_chunks
        streamed = tool_chunks[0]["choices"][0]["delta"]["tool_calls"]
        assert [t["index"] for t in streamed] == [0, 1]
        assert streamed[0]["function"]["name"] == "exec"
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"

    def test_null_content_without_tool_calls_does_not_crash(self):
        resp = JSONResponse(
            content={"choices": [{"message": {"role": "assistant", "content": None}}]}
        )
        chunks = _collect_sse(llm_proxy._wrap_json_as_sse(resp))
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


class TestAutoRetryPopsOnlyElapsedTiers:
    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    def test_long_reset_tier_stays_tripped(self, client):
        reset_state()
        phase = {"retry": False}
        retry_providers: list[str] = []

        async def fake_sleep(_s):
            phase["retry"] = True

        async def mock_call(provider, models, body, api_key, deadline=None):
            if phase["retry"]:
                retry_providers.append(provider)
                return mock_response(200)
            secs = "5" if provider == "openrouter" else "25"
            return mock_response(
                429, {"error": "rate limited"}, headers={"retry-after": secs}
            )

        with (
            patch("llm._call_provider", side_effect=mock_call),
            patch("llm_proxy.asyncio.sleep", side_effect=fake_sleep),
        ):
            r = client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
        assert "_clawrange_tier" in r.json()
        assert retry_providers
        assert "zai" not in retry_providers


class TestTrySingleTierGarbage:
    @pytest.mark.parametrize(
        "resp",
        [
            httpx.Response(200, content=b"<html>not json</html>"),
            httpx.Response(200, json={"choices": []}),
            httpx.Response(200, json={"choices": [{"nomessage": 1}]}),
            httpx.Response(200, json=["list"]),
        ],
    )
    @patch.dict("os.environ", FAKE_ENV)
    def test_garbage_records_failure(self, resp):
        tier = llm.CONFIG["tiers"][0]
        with patch("llm._call_provider", AsyncMock(return_value=resp)):
            out = asyncio.run(
                llm_proxy._try_single_tier(tier, llm_proxy._ChatRun({"messages": []}))
            )
        assert out is None
        assert llm._circuit_state[tier["name"]]["failures"] == 1


class TestBackgroundTasksHeld:
    def test_spawn_keeps_reference_until_done(self):
        async def run():
            gate = asyncio.Event()

            async def work():
                await gate.wait()

            task = llm._spawn_background(work())
            assert task in llm._background_tasks
            gate.set()
            await task
            await asyncio.sleep(0)
            assert task not in llm._background_tasks

        asyncio.run(run())

    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    def test_status_message_deleted_even_on_error(self, client):
        delete = AsyncMock()
        with (
            patch("telegram.send_status", AsyncMock(return_value=42)),
            patch("telegram.send_typing", AsyncMock()),
            patch("telegram.delete_message", delete),
            patch(
                "llm_proxy._handle_non_streaming",
                AsyncMock(side_effect=RuntimeError("x")),
            ),
        ):
            with pytest.raises(RuntimeError):
                client.post("/v1/chat/completions", json=CHAT_BODY, headers=AUTH_HEADER)
        delete.assert_awaited_once_with(42)


class TestRequestValidation:
    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"content": b"not json"},
            {"json": [1, 2]},
            {"json": {"messages": "hello"}},
            {"json": {"messages": [1, "a"]}},
        ],
    )
    def test_chat_bad_body_is_400(self, kwargs, client):
        r = client.post(
            "/v1/chat/completions",
            headers={**AUTH_HEADER, "Content-Type": "application/json"},
            **kwargs,
        )
        assert r.status_code == 400

    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    @pytest.mark.parametrize("kwargs", [{"content": b"nope"}, {"json": ["x"]}])
    def test_embeddings_bad_body_is_400(self, kwargs, client):
        r = client.post(
            "/v1/embeddings",
            headers={**AUTH_HEADER, "Content-Type": "application/json"},
            **kwargs,
        )
        assert r.status_code == 400


class TestTierHintBoundary:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("please use !claude for this", "openrouter-paid"),
            ("!paid summarize", "openrouter-paid"),
            ("look at foo!claude bar", None),
            ("see https://x.io/a!paid", None),
            ("!claudette is a name", None),
            ("tidy the !paid-invoices folder", None),
            ("close the !sub-task", None),
            ("answer in depth !paid", "openrouter-paid"),
            ("answer in depth (short) !paid.", "openrouter-paid"),
        ],
    )
    def test_boundaries(self, text, expected):
        got = llm_proxy._detect_tier_hint([{"role": "user", "content": text}])
        assert got == expected


class TestDeadCodeRemoved:
    @pytest.mark.parametrize(
        "name", ["_safe_notify", "_TASK_TRIGGERS", "_strip_prefix"]
    )
    def test_removed(self, name):
        for module in (llm, llm_proxy, provider_errors, reply_filters):
            assert not hasattr(module, name)


# ─── claude-sub bridge contract ──────────────────────────────────


def _bridge_error(status, code, message="x"):
    return mock_response(status, {"error": {"message": message, "code": code}})


class TestBridgeErrorCodes:
    """The bridge's error.code separates a busy or confused bridge (skip the
    tier this time, no breaker hit) from a broken one."""

    def setup_method(self):
        reset_state()
        llm._tier_failure_reason.clear()

    @pytest.mark.parametrize(
        ("status", "code", "want"),
        [
            (503, "busy", "bridge busy"),
            (502, "bad_reply", "bad reply"),
            (503, "login_expired", "login expired: run claude, then /login"),
            (504, "timeout", "no reply in time"),
        ],
    )
    def test_classified_by_code(self, status, code, want):
        assert provider_errors._classify_failure(_bridge_error(status, code)) == want

    @pytest.mark.parametrize(("status", "code"), [(503, "busy"), (502, "bad_reply")])
    @patch.dict("os.environ", FAKE_ENV)
    def test_background_skip_is_not_a_breaker_failure(self, status, code):
        tried: dict[str, int] = {}

        async def fake(provider, models, body, api_key, deadline=None):
            tried[provider] = tried.get(provider, 0) + 1
            if provider == "claude-sub":
                return _bridge_error(status, code)
            return mock_response(503, {"error": "upstream"})

        with (
            patch("llm._call_provider", side_effect=fake),
            patch("llm._check_openrouter_balance", AsyncMock(return_value=17.0)),
        ):
            for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD + 1):
                asyncio.run(llm._llm_call("hi"))
        assert llm._circuit_state.get("claude-sub", {}).get("failures", 0) == 0
        assert tried["claude-sub"] > llm.CIRCUIT_FAILURE_THRESHOLD
        assert not llm._circuit_open("claude-sub", probe=False)

    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    def test_chat_skip_is_not_a_breaker_failure(self, client):
        tried: dict[str, int] = {}

        async def fake(provider, models, body, api_key, deadline=None):
            tried[provider] = tried.get(provider, 0) + 1
            if provider == "claude-sub":
                return _bridge_error(502, "bad_reply")
            return mock_response(200)

        body = {"messages": [{"role": "user", "content": "!sub hi"}]}
        with patch("llm._call_provider", side_effect=fake):
            for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD + 1):
                client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert llm._circuit_state.get("claude-sub", {}).get("failures", 0) == 0
        assert tried["claude-sub"] > llm.CIRCUIT_FAILURE_THRESHOLD

    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    def test_chat_reason_names_the_bridge_code(self, client):
        """The 'no tier answered' reply names an expired login, not HTTP 503."""

        async def fake(provider, models, body, api_key, deadline=None):
            return _bridge_error(503, "login_expired")

        body = {"messages": [{"role": "user", "content": "!sub hi"}]}
        with patch("llm._call_provider", side_effect=fake):
            r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
        assert "login expired" in r.text
        assert llm._circuit_state["claude-sub"]["failures"] == 1

    @patch.dict("os.environ", FAKE_ENV)
    def test_background_sends_its_attempt_budget(self):
        seen = {}

        async def fake(provider, models, body, api_key, deadline=None):
            seen[provider] = deadline
            return mock_response(503, {"error": "upstream"})

        with (
            patch("llm._call_provider", side_effect=fake),
            patch("llm._check_openrouter_balance", AsyncMock(return_value=17.0)),
        ):
            asyncio.run(llm._llm_call("hi"))
        assert 0 < seen["claude-sub"] <= llm.BACKGROUND_ATTEMPT_TIMEOUT

    def test_deadline_header_only_for_the_bridge(self, monkeypatch):
        sent = {}

        class FakeClient:
            def __init__(self, timeout):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, headers, json):
                sent[url] = headers
                return mock_response(200)

        monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
        for provider in ("claude-sub", "openrouter"):
            asyncio.run(llm._call_provider(provider, ["m"], {}, "k", deadline=20))
        bridge = llm.PROVIDER_URLS["claude-sub"]
        other = llm.PROVIDER_URLS["openrouter"]
        assert sent[bridge]["X-Deadline-Seconds"] == "20"
        assert "X-Deadline-Seconds" not in sent[other]


# ─── preferred tier (claude-sub first, free race as fallback) ────


class TestPreferredTier:
    """The subscription answers whenever it can; the free race only runs
    when it is rate-limited, busy or failing."""

    def setup_method(self):
        reset_state()

    def _run(self, client, fake, n=1, text="hi"):
        calls: list[str] = []

        async def recording(provider, models, body, api_key, deadline=None):
            calls.append(provider)
            return await fake(provider)

        body = {"messages": [{"role": "user", "content": text}]}
        out = []
        with patch("llm._call_provider", side_effect=recording):
            for _ in range(n):
                r = client.post("/v1/chat/completions", json=body, headers=AUTH_HEADER)
                out.append(r.json())
        return calls, out

    def test_claude_sub_is_marked_preferred(self):
        tier = next(t for t in llm.CONFIG["tiers"] if t["name"] == "claude-sub")
        assert tier.get("preferred") is True

    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    def test_subscription_answers_alone_when_healthy(self, client):
        async def fake(provider):
            return mock_response(200)

        calls, out = self._run(client, fake)
        assert calls == ["claude-sub"]
        assert out[0]["_clawrange_tier"] == "claude-sub"

    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    def test_rate_limited_subscription_falls_back_then_is_skipped(self, client):
        async def fake(provider):
            if provider == "claude-sub":
                return mock_response(429, SUB_USAGE_LIMIT)
            return mock_response(200)

        calls, out = self._run(client, fake, n=2)
        # First message: subscription tried, rate-limited, free race answers.
        # Second: the open breaker skips the subscription entirely.
        assert calls == ["claude-sub", "openrouter", "openrouter"]
        assert [o["_clawrange_tier"] for o in out] == ["openrouter-free"] * 2

    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    def test_busy_subscription_falls_back_without_tripping(self, client):
        async def fake(provider):
            if provider == "claude-sub":
                return _bridge_error(503, "busy")
            return mock_response(200)

        calls, out = self._run(client, fake, n=2)
        assert calls == ["claude-sub", "openrouter"] * 2
        assert out[1]["_clawrange_tier"] == "openrouter-free"

    @patch.dict("os.environ", FAKE_ENV)
    def test_background_tries_the_subscription_first(self):
        calls: list[str] = []

        async def fake(provider, models, body, api_key, deadline=None):
            calls.append(provider)
            return mock_response(200)

        with (
            patch("llm._call_provider", side_effect=fake),
            patch("llm._check_openrouter_balance", AsyncMock(return_value=17.0)),
        ):
            assert asyncio.run(llm._llm_call("hi"))
        assert calls == ["claude-sub"]


@patch.dict("os.environ", FAKE_ENV)
def test_tier_network_notice_names_an_error_without_a_message():
    """In a DNS outage the owner's Telegram notice ended at the colon."""
    tier = llm.CONFIG["tiers"][0]
    with (
        patch("llm._call_provider", AsyncMock(side_effect=httpx.ConnectError(""))),
        patch("llm._log_tier_event") as notify,
    ):
        out = asyncio.run(
            llm_proxy._try_single_tier(tier, llm_proxy._ChatRun({"messages": []}))
        )
    assert out is None
    assert notify.call_args.args[1].endswith(": ConnectError")
