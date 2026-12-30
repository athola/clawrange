"""The provider layer (llm.py): tiers, breakers, balance and background calls."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import digest
import heartbeat
import llm
import provider_errors
from tests.helpers import (
    AUTH_HEADER,
    FAKE_ENV,
    HEARTBEAT_BODY,
    SUB_USAGE_LIMIT,
    mock_response,
    reset_state,
)

# ─── Notification Debouncing ─────────────────────────────────────


class TestNotificationDebouncing:
    """Verify notifications are debounced per tier."""

    def setup_method(self):
        reset_state()

    def test_first_call_allows_notification(self):
        from llm import _alert_due

        assert _alert_due("test-tier") is True

    def test_immediate_repeat_is_debounced(self):
        from llm import _alert_due

        _alert_due("test-tier")  # first call — allowed
        assert _alert_due("test-tier") is False  # debounced

    def test_different_tiers_are_independent(self):
        from llm import _alert_due

        _alert_due("tier-a")
        assert _alert_due("tier-b") is True  # different tier, not debounced

    def test_debounce_expires(self):
        import llm

        # Relative to the clock, not 0: time.monotonic() counts from boot,
        # so on a freshly booted CI runner 0 is still inside the window.
        llm._notification_last_sent["test-tier"] = (
            time.monotonic() - llm._NOTIFICATION_DEBOUNCE_SECONDS - 1
        )
        assert llm._alert_due("test-tier") is True

    def test_debounce_expires_on_freshly_booted_host(self, monkeypatch):
        import llm

        monkeypatch.setattr(llm.time, "monotonic", lambda: 50.0)
        llm._notification_last_sent["test-tier"] = (
            50.0 - llm._NOTIFICATION_DEBOUNCE_SECONDS - 1
        )
        assert llm._alert_due("test-tier") is True


# ─── Reset Parsing ──────────────────────────────────────────────────


class TestResetSecondsParsing:
    """Verify numeric reset time extraction for auto-retry decisions."""

    def test_message_reset_reads_seconds_minutes_and_limits(self):
        from provider_errors import _message_reset

        assert _message_reset("try again in 30 seconds") == (30, "in 30s")
        assert _message_reset("Rate limit resets in 5 minutes") == (300, "in ~5min")
        assert _message_reset("upstream provider throttled")[0] == 20
        secs, text = _message_reset("exceeded daily free limit")
        assert secs == 86400 and "24h" in text
        assert _message_reset("something went wrong") is None

    def test_get_reset_seconds_from_retry_after_header(self):
        from provider_errors import _get_reset_seconds

        resp = httpx.Response(429, content=b"{}", headers={"retry-after": "15"})
        assert _get_reset_seconds(resp) == 15


# ─── Rate Limit Detection ───────────────────────────────────────


class TestRateLimitDetection:
    """Verify rate limit detection from status codes and response bodies."""

    def test_429_is_rate_limited(self):
        from provider_errors import _is_rate_limited

        resp = httpx.Response(429, content=b'{"error": "too many"}')
        assert _is_rate_limited(resp) is True

    def test_400_with_rate_limit_message_detected(self):
        from provider_errors import _is_rate_limited

        body = json.dumps({"error": {"message": "Rate limit exceeded for free tier"}})
        resp = httpx.Response(400, content=body.encode())
        assert _is_rate_limited(resp) is True

    def test_400_without_rate_limit_not_detected(self):
        from provider_errors import _is_rate_limited

        body = json.dumps({"error": {"message": "Invalid request format"}})
        resp = httpx.Response(400, content=body.encode())
        assert _is_rate_limited(resp) is False

    def test_200_is_not_rate_limited(self):
        from provider_errors import _is_rate_limited

        resp = httpx.Response(200, content=b"{}")
        assert _is_rate_limited(resp) is False

    def test_get_reset_from_retry_after_seconds(self):
        from provider_errors import _get_reset_info

        resp = httpx.Response(429, content=b"{}", headers={"retry-after": "90"})
        result = _get_reset_info(resp)
        assert result == "in 90s"

    def test_get_reset_from_retry_after_minutes(self):
        from provider_errors import _get_reset_info

        resp = httpx.Response(429, content=b"{}", headers={"retry-after": "3600"})
        result = _get_reset_info(resp)
        assert result == "in ~60min"

    def test_get_reset_empty_when_no_headers(self):
        from provider_errors import _get_reset_info

        resp = httpx.Response(429, content=b"{}")
        assert _get_reset_info(resp) == ""


# ─── Irrelevant Citation Filtering ────────────────────────────────


@pytest.mark.usefixtures("marketing_persona")
class TestIrrelevantCitationFiltering:
    """Belt-and-suspenders: even if the prompt-stripping fix lets a stray
    Halo token through, the citation-extraction layer drops Halopedia and
    other character-backstory URLs so the user's Telegram message stays
    clean."""

    def test_drops_halopedia_citations(self):
        from llm import _extract_openrouter_citations

        annotations = [
            {
                "type": "url_citation",
                "url_citation": {
                    "url": "https://www.halopedia.org/John-117",
                    "title": "John-117 - Character - Halopedia, the Halo wiki",
                    "content": "Master Chief Petty Officer John-117",
                },
            },
            {
                "type": "url_citation",
                "url_citation": {
                    "url": "https://github.com/anthropics/claude-code",
                    "title": "Claude Code plugin marketplace",
                    "content": "Plugin marketplace for Claude Code",
                },
            },
        ]
        out = _extract_openrouter_citations(annotations)
        assert "halopedia" not in out.lower()
        assert "John-117" not in out
        # The legitimate citation survives
        assert "claude-code" in out

    def test_drops_wikipedia_character_pages(self):
        from llm import _extract_openrouter_citations

        annotations = [
            {
                "type": "url_citation",
                "url_citation": {
                    "url": "https://en.wikipedia.org/wiki/Master_Chief_(Halo)",
                    "title": "Master Chief (Halo)",
                    "content": "Master Chief Petty Officer John-117",
                },
            },
        ]
        out = _extract_openrouter_citations(annotations)
        assert out == ""

    def test_keeps_legitimate_results(self):
        from llm import _extract_openrouter_citations

        annotations = [
            {
                "type": "url_citation",
                "url_citation": {
                    "url": "https://news.ycombinator.com/item?id=12345",
                    "title": "Show HN: AI agent framework",
                    "content": "Open source agent framework",
                },
            },
        ]
        out = _extract_openrouter_citations(annotations)
        assert "ycombinator" in out


# ─── Circuit Breaker State ───────────────────────────────────────


class TestCircuitBreakerState:
    """Direct unit tests for _record_failure, _record_success, _record_rate_limit."""

    def setup_method(self):
        reset_state()

    def test_record_failure_increments(self):
        import llm

        llm._record_failure("test-tier")
        assert llm._circuit_state["test-tier"]["failures"] == 1
        llm._record_failure("test-tier")
        assert llm._circuit_state["test-tier"]["failures"] == 2

    def test_record_success_clears_state(self):
        import llm

        llm._record_failure("test-tier")
        llm._record_failure("test-tier")
        assert "test-tier" in llm._circuit_state
        llm._record_success("test-tier")
        assert "test-tier" not in llm._circuit_state

    def test_record_success_on_clean_tier_is_noop(self):
        import llm

        llm._record_success("nonexistent")
        assert "nonexistent" not in llm._circuit_state

    def test_record_rate_limit_trips_immediately(self):
        import llm

        llm._record_rate_limit("test-tier")
        assert llm._circuit_open("test-tier") is True

    def test_circuit_closed_below_threshold(self):
        import llm

        llm._record_failure("test-tier")
        llm._record_failure("test-tier")
        assert llm._circuit_open("test-tier") is False

    def test_circuit_opens_at_threshold(self):
        import llm

        for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD):
            llm._record_failure("test-tier")
        assert llm._circuit_open("test-tier") is True

    def test_circuit_resets_after_cooldown(self):
        import time

        import llm

        llm._record_rate_limit("test-tier")
        assert llm._circuit_open("test-tier") is True
        # Fake the last_failure to be in the past
        llm._circuit_state["test-tier"]["last_failure"] = (
            time.monotonic() - llm.CIRCUIT_COOLDOWN_SECONDS - 1
        )
        # Half-open: one probe is allowed, state is kept until it succeeds.
        assert llm._circuit_open("test-tier") is False
        assert "test-tier" in llm._circuit_state
        llm._record_success("test-tier")
        assert "test-tier" not in llm._circuit_state


# ─── _call_provider() ────────────────────────────────────────────


@patch.dict("os.environ", FAKE_ENV)
class TestCallProvider:
    """Unit tests for _call_provider() HTTP construction."""

    def _make_mock_client(self):
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response(200))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        return mock_client

    def test_posts_to_correct_url(self):
        import asyncio

        import llm

        mock_client = self._make_mock_client()
        with patch("llm.httpx.AsyncClient", return_value=mock_client):
            asyncio.run(
                llm._call_provider(
                    "openrouter", ["model-a"], {"messages": []}, "key-123"
                )
            )
        call_kwargs = mock_client.post.call_args
        assert "openrouter.ai" in call_kwargs.args[0]
        assert call_kwargs.kwargs["json"]["model"] == "model-a"

    def test_openrouter_multi_model_adds_models_field(self):
        import asyncio

        import llm

        mock_client = self._make_mock_client()
        with patch("llm.httpx.AsyncClient", return_value=mock_client):
            asyncio.run(
                llm._call_provider(
                    "openrouter", ["model-a", "model-b"], {"messages": []}, "key-123"
                )
            )
        payload = mock_client.post.call_args.kwargs["json"]
        assert payload["model"] == "model-a"
        assert payload["models"] == ["model-a", "model-b"]

    def test_claude_sub_single_model_no_models_field(self):
        import asyncio

        import llm

        mock_client = self._make_mock_client()
        with patch("llm.httpx.AsyncClient", return_value=mock_client):
            asyncio.run(
                llm._call_provider(
                    "claude-sub", ["sonnet"], {"messages": []}, "key-456"
                )
            )
        payload = mock_client.post.call_args.kwargs["json"]
        assert payload["model"] == "sonnet"
        assert "models" not in payload

    def test_auth_header_set(self):
        import asyncio

        import llm

        mock_client = self._make_mock_client()
        with patch("llm.httpx.AsyncClient", return_value=mock_client):
            asyncio.run(
                llm._call_provider(
                    "openrouter", ["m"], {"messages": []}, "my-secret-key"
                )
            )
        headers = mock_client.post.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer my-secret-key"


# ─── Balance Cache ───────────────────────────────────────────────


class TestBalanceCache:
    """Test _check_openrouter_balance caching behavior."""

    def setup_method(self):
        reset_state()

    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"})
    def test_returns_cached_value_within_interval(self):
        """Second call within 5 min should return cached value without HTTP call."""
        import asyncio
        import time

        import llm

        llm._balance_cache.clear()
        # Pre-populate cache
        llm._balance_cache["remaining"] = 15.0
        llm._balance_cache["checked_at"] = time.monotonic()

        try:
            result = asyncio.run(llm._check_openrouter_balance())
            assert result == 15.0  # Returned cached, no HTTP call needed
        finally:
            llm._balance_cache.clear()

    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"})
    def test_refetches_after_interval(self):
        """After cache expires, should make a new HTTP call."""
        import asyncio
        import time

        import llm

        llm._balance_cache.clear()
        # Set cache as expired
        llm._balance_cache["remaining"] = 15.0
        llm._balance_cache["checked_at"] = (
            time.monotonic() - llm._BALANCE_CHECK_INTERVAL - 1
        )

        mock_resp = httpx.Response(
            200,
            content=json.dumps(
                {"data": {"total_credits": 20.0, "total_usage": 8.0}}
            ).encode(),
        )
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        try:
            with patch("llm.httpx.AsyncClient", return_value=mock_client):
                result = asyncio.run(llm._check_openrouter_balance())
            assert result == 12.0  # 20.0 - 8.0
            mock_client.get.assert_called_once()
        finally:
            llm._balance_cache.clear()

    def test_returns_none_when_api_key_missing(self):
        import asyncio

        import llm

        llm._balance_cache.clear()

        try:
            with patch.dict("os.environ", {"OPENROUTER_API_KEY": ""}):
                result = asyncio.run(llm._check_openrouter_balance())
            assert result is None
        finally:
            llm._balance_cache.clear()

    @patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"})
    def test_returns_stale_cache_on_http_error(self):
        """If the API call fails, return the last known value."""
        import asyncio
        import time

        import llm

        llm._balance_cache.clear()
        # Stale cache
        llm._balance_cache["remaining"] = 10.0
        llm._balance_cache["checked_at"] = (
            time.monotonic() - llm._BALANCE_CHECK_INTERVAL - 1
        )

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("failed"))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        try:
            with patch("llm.httpx.AsyncClient", return_value=mock_client):
                result = asyncio.run(llm._check_openrouter_balance())
            assert result == 10.0  # Stale cache returned
        finally:
            llm._balance_cache.clear()


# ─── Notification Debouncing ─────────────────────────────────────


class TestShouldNotify:
    """GIVEN the _alert_due debounce guard
    WHEN called for a tier
    THEN it should allow the first call and suppress duplicates within the interval."""

    def setup_method(self):
        reset_state()

    def test_first_call_returns_true(self):
        import llm

        assert llm._alert_due("test-tier") is True

    def test_second_call_within_interval_returns_false(self):
        import llm

        llm._alert_due("test-tier")
        assert llm._alert_due("test-tier") is False

    def test_different_tiers_are_independent(self):
        import llm

        assert llm._alert_due("tier-a") is True
        assert llm._alert_due("tier-b") is True
        # tier-a still suppressed
        assert llm._alert_due("tier-a") is False

    def test_allows_after_debounce_expires(self):
        import time

        import llm

        llm._alert_due("test-tier")
        # Fake the timestamp to be in the past
        llm._notification_last_sent["test-tier"] = (
            time.monotonic() - llm._NOTIFICATION_DEBOUNCE_SECONDS - 1
        )
        assert llm._alert_due("test-tier") is True


# ─── Rate Limit Detail Extraction ────────────────────────────────


class TestGetRateLimitDetail:
    """GIVEN a rate-limited HTTP response
    WHEN _get_rate_limit_detail is called
    THEN it should extract provider name and error context."""

    def test_extracts_provider_and_raw(self):
        from provider_errors import _get_rate_limit_detail

        resp = httpx.Response(
            429,
            content=json.dumps(
                {
                    "error": {
                        "message": "rate limited",
                        "metadata": {
                            "provider_name": "DeepSeek",
                            "raw": "Too many requests, retry in 30s",
                        },
                    }
                }
            ).encode(),
        )
        detail = _get_rate_limit_detail(resp)
        assert "DeepSeek" in detail
        assert "Too many requests" in detail

    def test_provider_only(self):
        from provider_errors import _get_rate_limit_detail

        resp = httpx.Response(
            429,
            content=json.dumps(
                {
                    "error": {
                        "message": "rate limited",
                        "metadata": {"provider_name": "Anthropic"},
                    }
                }
            ).encode(),
        )
        detail = _get_rate_limit_detail(resp)
        assert "Anthropic" in detail

    def test_raw_only(self):
        from provider_errors import _get_rate_limit_detail

        resp = httpx.Response(
            429,
            content=json.dumps(
                {
                    "error": {
                        "message": "rate limited",
                        "metadata": {"raw": "quota exceeded"},
                    }
                }
            ).encode(),
        )
        detail = _get_rate_limit_detail(resp)
        assert "quota exceeded" in detail

    def test_no_metadata_returns_empty(self):
        from provider_errors import _get_rate_limit_detail

        resp = httpx.Response(
            429, content=json.dumps({"error": {"message": "nope"}}).encode()
        )
        assert _get_rate_limit_detail(resp) == ""

    def test_malformed_json_returns_empty(self):
        from provider_errors import _get_rate_limit_detail

        resp = httpx.Response(429, content=b"not json")
        assert _get_rate_limit_detail(resp) == ""


# ─── Reset Seconds Extraction ────────────────────────────────────


class TestGetResetSeconds:
    """GIVEN a rate-limited response with timing info
    WHEN _get_reset_seconds is called
    THEN it should return seconds until reset."""

    def test_retry_after_header(self):
        from provider_errors import _get_reset_seconds

        resp = httpx.Response(429, headers={"retry-after": "45"}, content=b"")
        assert _get_reset_seconds(resp) == 45

    def test_retry_after_minimum_one(self):
        from provider_errors import _get_reset_seconds

        resp = httpx.Response(429, headers={"retry-after": "0"}, content=b"")
        assert _get_reset_seconds(resp) == 1

    def test_body_retry_after_in_metadata(self):
        from provider_errors import _get_reset_seconds

        resp = httpx.Response(
            429,
            content=json.dumps(
                {
                    "error": {
                        "message": "rate limited",
                        "metadata": {"retry_after": "30"},
                    }
                }
            ).encode(),
        )
        assert _get_reset_seconds(resp) == 30

    def test_message_with_seconds(self):
        from provider_errors import _get_reset_seconds

        resp = httpx.Response(
            429,
            content=json.dumps(
                {"error": {"message": "Please retry in 20 seconds"}}
            ).encode(),
        )
        assert _get_reset_seconds(resp) == 20

    def test_message_with_minutes(self):
        from provider_errors import _get_reset_seconds

        resp = httpx.Response(
            429,
            content=json.dumps(
                {"error": {"message": "Rate limit resets in 5 minutes"}}
            ).encode(),
        )
        assert _get_reset_seconds(resp) == 300

    def test_returns_none_when_no_info(self):
        from provider_errors import _get_reset_seconds

        resp = httpx.Response(429, content=b"{}")
        assert _get_reset_seconds(resp) is None


# ─── Tier Change Notification ────────────────────────────────────


class TestNotifyTierChange:
    """GIVEN the tier tracking state
    WHEN _remember_tier is called
    THEN it should update _last_tier_used and log transitions."""

    def setup_method(self):
        reset_state()
        import llm

        llm._last_tier_used = None

    def test_sets_initial_tier(self):

        import llm

        llm._remember_tier("openrouter-free")
        assert llm._last_tier_used == "openrouter-free"

    def test_updates_on_change(self):

        import llm

        llm._last_tier_used = "openrouter-free"
        llm._remember_tier("claude-sub")
        assert llm._last_tier_used == "claude-sub"

    def test_same_tier_no_notification(self):

        import llm

        llm._last_tier_used = "claude-sub"
        with patch.object(llm, "_log_tier_event") as mock_bg:
            llm._remember_tier("claude-sub")
        mock_bg.assert_not_called()

    def test_different_tier_triggers_notification(self):

        import llm

        llm._last_tier_used = "openrouter-free"
        with patch.object(llm, "_log_tier_event") as mock_bg:
            llm._remember_tier("claude-sub")
        mock_bg.assert_called_once()
        assert "openrouter-free" in mock_bg.call_args.args[1]
        assert "claude-sub" in mock_bg.call_args.args[1]


# ─── Rate Limit Body Detection ───────────────────────────────────


class TestIsRateLimitedBodyParsing:
    """GIVEN non-429 responses with rate limit keywords in the body
    WHEN _is_rate_limited is called
    THEN it should detect rate limiting from error message text."""

    def test_400_with_rate_limit_keyword_in_error_dict(self):
        from provider_errors import _is_rate_limited

        resp = httpx.Response(
            400,
            content=json.dumps(
                {
                    "error": {
                        "message": "You have exceeded the rate limit for this model"
                    }
                }
            ).encode(),
        )
        assert _is_rate_limited(resp) is True

    def test_403_with_too_many_requests(self):
        from provider_errors import _is_rate_limited

        resp = httpx.Response(
            403,
            content=json.dumps(
                {"error": {"message": "Too many requests from this IP"}}
            ).encode(),
        )
        assert _is_rate_limited(resp) is True

    def test_400_with_string_error_field(self):
        from provider_errors import _is_rate_limited

        resp = httpx.Response(
            400,
            content=json.dumps({"error": "rate_limit_exceeded"}).encode(),
        )
        assert _is_rate_limited(resp) is True

    def test_400_without_keywords_not_rate_limited(self):
        from provider_errors import _is_rate_limited

        resp = httpx.Response(
            400,
            content=json.dumps({"error": {"message": "invalid model name"}}).encode(),
        )
        assert _is_rate_limited(resp) is False

    def test_500_never_treated_as_rate_limit(self):
        from provider_errors import _is_rate_limited

        resp = httpx.Response(
            500,
            content=json.dumps(
                {"error": {"message": "rate limit internal error"}}
            ).encode(),
        )
        assert _is_rate_limited(resp) is False


class TestNonWebSearchTierIteration:
    """Non-search calls iterate CONFIG['tiers'] in order, first wins."""

    @patch.dict("os.environ", FAKE_ENV)
    @patch("llm._call_provider", new_callable=AsyncMock)
    @patch("llm._circuit_open", return_value=False)
    def test_non_web_search_uses_all_tiers(self, _cb, mock_call):
        """When web_search=False, all tiers are available (first wins)."""
        import asyncio

        from llm import _llm_call

        mock_call.return_value = httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "hello"}}]},
        )

        result = asyncio.run(_llm_call("greet me", max_tokens=100, web_search=False))

        assert result == "hello"
        assert mock_call.call_count == 1
        # The preferred tier (the subscription) goes first
        assert mock_call.call_args[0][0] == "claude-sub"


class TestOpenRouterCitationExtraction:
    """Extract url_citation annotations from OpenRouter :online responses."""

    def test_extracts_url_citations(self):
        from llm import _extract_openrouter_citations

        annotations = [
            {
                "type": "url_citation",
                "url_citation": {
                    "url": "https://example.com/a",
                    "title": "Example A",
                    "content": "snippet A",
                    "start_index": 0,
                    "end_index": 10,
                },
            },
            {
                "type": "url_citation",
                "url_citation": {
                    "url": "https://example.com/b",
                    "title": "Example B",
                    "content": "snippet B",
                },
            },
        ]
        result = _extract_openrouter_citations(annotations)
        assert "https://example.com/a" in result
        assert "https://example.com/b" in result
        assert "Example A" in result
        assert "1." in result
        assert "2." in result

    def test_empty_returns_empty(self):
        from llm import _extract_openrouter_citations

        assert _extract_openrouter_citations([]) == ""

    def test_non_url_citation_ignored(self):
        from llm import _extract_openrouter_citations

        annotations = [{"type": "function_call"}]
        assert _extract_openrouter_citations(annotations) == ""

    @patch.dict("os.environ", FAKE_ENV)
    @patch("llm._call_provider", new_callable=AsyncMock)
    @patch("llm._circuit_open", return_value=False)
    # Search is paid: it needs a known balance above the floor (#23).
    @patch("llm._check_openrouter_balance", AsyncMock(return_value=50.0))
    def test_openrouter_citations_appended_to_content(self, _cb, mock_call):
        """OpenRouter response with content + annotations merges them."""
        import asyncio

        from llm import _llm_call

        mock_call.return_value = httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Here is the answer.",
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "url_citation": {
                                        "url": "https://example.com",
                                        "title": "Source",
                                        "content": "Some context",
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )
        result = asyncio.run(_llm_call("find stuff", max_tokens=500, web_search=True))

        assert result is not None
        assert "Here is the answer." in result
        assert "https://example.com" in result
        assert "Source" in result


class TestBalanceFailureBackoff:
    """A failed credits lookup used to leave checked_at untouched, so during
    an OpenRouter outage every request re-ran a 10s-timeout HTTP call (twice
    per chat request, before any tier started). Back off after a failure."""

    def test_failure_not_retried_immediately(self, monkeypatch):
        import asyncio

        import llm

        calls = {"n": 0}

        class FailingClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, *a, **k):
                calls["n"] += 1
                raise httpx.ConnectError("down")

        monkeypatch.setenv("OPENROUTER_API_KEY", "k")
        monkeypatch.setattr(llm.httpx, "AsyncClient", FailingClient)
        monkeypatch.setattr(
            llm, "_balance_cache", {"remaining": 42.0, "checked_at": None}
        )
        assert asyncio.run(llm._check_openrouter_balance()) == 42.0
        assert asyncio.run(llm._check_openrouter_balance()) == 42.0
        assert calls["n"] == 1


class TestBackgroundLlmCallFreeTiersOnly:
    @patch.dict("os.environ", FAKE_ENV)
    def test_llm_call_never_uses_paid_tier(self):
        paid = next(t for t in llm.CONFIG["tiers"] if t["name"] == "openrouter-paid")
        seen: list[list[str]] = []

        async def fail(provider, models, body, api_key, deadline=None):
            seen.append(list(models))
            return mock_response(500, {"error": "boom"})

        with patch("llm._call_provider", side_effect=fail):
            assert asyncio.run(llm._llm_call("hi")) is None
        assert seen
        assert paid["models"] not in seen

    @patch.dict("os.environ", FAKE_ENV)
    def test_llm_call_skips_tier_missing_from_provider_urls(self, monkeypatch):
        monkeypatch.delitem(llm.PROVIDER_URLS, "claude-sub")
        providers: list[str] = []

        async def fail(provider, models, body, api_key, deadline=None):
            providers.append(provider)
            return mock_response(500, {"error": "boom"})

        with patch("llm._call_provider", side_effect=fail):
            asyncio.run(llm._llm_call("hi"))
        assert "zai" not in providers


class TestLlmCallExceptionHandling:
    @patch.dict("os.environ", FAKE_ENV)
    def test_exception_logged_and_recorded(self, caplog):
        async def boom(provider, models, body, api_key, deadline=None):
            raise RuntimeError("kaput")

        with patch("llm._call_provider", side_effect=boom):
            with caplog.at_level("WARNING", logger=llm.logger.name):
                assert asyncio.run(llm._llm_call("hi")) is None
        assert "kaput" in caplog.text
        assert any(s["failures"] >= 1 for s in llm._circuit_state.values())

    @patch.dict("os.environ", FAKE_ENV)
    def test_429_in_background_call_trips_breaker(self):
        async def limited(provider, models, body, api_key, deadline=None):
            return mock_response(429, {"error": "rate limited"})

        with patch("llm._call_provider", side_effect=limited):
            asyncio.run(llm._llm_call("hi"))
        assert llm._circuit_open("openrouter-free", probe=False)


class TestFailureReasons:
    """An outage must say why each tier failed, not just "unreachable"."""

    def setup_method(self):
        reset_state()
        llm._tier_failure_reason.clear()

    @pytest.mark.parametrize(
        ("status", "body", "want"),
        [
            (429, SUB_USAGE_LIMIT, "rate-limited"),
            (402, {"error": {"message": "Insufficient credits"}}, "out of credit"),
            (429, {"error": {"message": "insufficient_quota"}}, "out of credit"),
            (429, {"error": "rate limited"}, "rate-limited"),
            (401, {"error": {"message": "invalid api key"}}, "API key rejected"),
            (503, {"error": "upstream"}, "HTTP 503"),
        ],
    )
    def test_classifies_http_failures(self, status, body, want):
        assert provider_errors._classify_failure(mock_response(status, body)) == want

    @patch.dict("os.environ", FAKE_ENV)
    def test_summary_names_each_tier_and_its_cause(self):
        """GIVEN openrouter-free answers empty and claude-sub hit its usage limit
        WHEN a background call fails on every tier
        THEN the summary says so per tier, and that paid was not tried."""

        async def fake(provider, models, body, api_key, deadline=None):
            if provider == "claude-sub":
                return mock_response(429, SUB_USAGE_LIMIT)
            return mock_response(200, {"choices": [{"message": {"content": ""}}]})

        with (
            patch("llm._call_provider", side_effect=fake),
            patch("llm._check_openrouter_balance", AsyncMock(return_value=17.0)),
        ):
            assert asyncio.run(llm._llm_call("hi")) is None
        summary = llm.describe_last_failure()
        assert "openrouter-free: empty reply" in summary
        assert "claude-sub: rate-limited" in summary
        assert "openrouter-paid: not tried (paid is opt-in)" in summary

    @patch.dict("os.environ", FAKE_ENV)
    def test_open_breaker_keeps_the_cause_that_tripped_it(self):
        """GIVEN claude-sub tripped its breaker on a usage limit
        WHEN the next call skips it
        THEN the summary still says rate-limited, not just breaker open."""

        async def fake(provider, models, body, api_key, deadline=None):
            if provider == "claude-sub":
                return mock_response(429, SUB_USAGE_LIMIT)
            return mock_response(503, {"error": "upstream"})

        with (
            patch("llm._call_provider", side_effect=fake),
            patch("llm._check_openrouter_balance", AsyncMock(return_value=17.0)),
        ):
            asyncio.run(llm._llm_call("hi"))
            asyncio.run(llm._llm_call("hi"))
        summary = llm.describe_last_failure()
        assert "claude-sub: rate-limited (breaker open)" in summary

    @patch.dict("os.environ", FAKE_ENV)
    def test_depleted_openrouter_is_named_out_of_credit(self):
        """GIVEN the OpenRouter balance is at zero and claude-sub answers malformed
        WHEN a background call fails
        THEN OpenRouter reads as out of credit without being called, and
        claude-sub's reply is named malformed."""
        called = []

        async def fake(provider, models, body, api_key, deadline=None):
            called.append(provider)
            return httpx.Response(200, content=b"not json")

        with (
            patch("llm._call_provider", side_effect=fake),
            patch("llm._check_openrouter_balance", AsyncMock(return_value=0.0)),
        ):
            assert asyncio.run(llm._llm_call("hi")) is None
        summary = llm.describe_last_failure()
        assert "openrouter-free: out of credit (balance" in summary
        assert "claude-sub: malformed reply" in summary
        assert called == ["claude-sub"]

    @patch.dict("os.environ", FAKE_ENV)
    def test_success_clears_the_summary(self):
        async def ok(provider, models, body, api_key, deadline=None):
            return mock_response(200)

        llm._last_call_failures["claude-sub"] = "out of credit"
        with (
            patch("llm._call_provider", side_effect=ok),
            patch("llm._check_openrouter_balance", AsyncMock(return_value=17.0)),
        ):
            assert asyncio.run(llm._llm_call("hi"))
        assert llm.describe_last_failure() == ""

    @patch.dict("os.environ", FAKE_ENV)
    @patch("auth.PROXY_AUTH_TOKEN", "test-token")
    @patch("telegram.notify", new_callable=AsyncMock, return_value=True)
    def test_requeue_digest_line_says_why(self, _n, brain_db, client):
        """GIVEN every tier fails with known causes
        WHEN the heartbeat re-queues a task
        THEN its digest line names those causes instead of "LLM unreachable"."""
        for key in ("stale_tasks", "llm_thinking"):
            heartbeat._proactive_state[key] = time.monotonic()
        t = brain_db.create_task("Summarize the open deals")

        async def fake(provider, models, body, api_key, deadline=None):
            if provider == "claude-sub":
                return mock_response(429, SUB_USAGE_LIMIT)
            return mock_response(200, {"choices": [{"message": {"content": ""}}]})

        with (
            patch("llm._call_provider", side_effect=fake),
            patch("llm._check_openrouter_balance", AsyncMock(return_value=17.0)),
        ):
            client.post(
                "/v1/chat/completions",
                json=HEARTBEAT_BODY,
                headers=AUTH_HEADER,
            )
        assert brain_db.get_task(t["id"])["status"] == "pending"
        line = next(ln for ln in digest._digest_state["lines"] if t["id"] in ln)
        assert "claude-sub: rate-limited" in line
        assert "openrouter-free: empty reply" in line
        assert "unreachable" not in line.lower()
        heartbeat._llm_retry_counts.clear()


class TestSearchPathDeadline:
    @patch.dict("os.environ", FAKE_ENV)
    # Search is paid: without a known balance above the floor it never
    # reaches the hung provider and the deadline would go untested (#23).
    @patch("llm._check_openrouter_balance", AsyncMock(return_value=50.0))
    def test_search_call_honours_deadline(self, monkeypatch):
        monkeypatch.setattr(llm, "LLM_CALL_DEADLINE", 0.05)

        async def hang(provider, models, body, api_key, deadline=None):
            await asyncio.sleep(10)

        async def run():
            return await asyncio.wait_for(
                llm._llm_call("q", web_search=True), timeout=2
            )

        with patch("llm._call_provider", side_effect=hang) as call:
            assert asyncio.run(run()) is None
        assert call.called


class TestSearchReasoningBudget:
    """The :online search model reasons by default; its reasoning ate the
    whole max_tokens and the reply came back empty (finish_reason=length)."""

    @patch.dict("os.environ", FAKE_ENV)
    @patch("llm._check_openrouter_balance", AsyncMock(return_value=50.0))
    def test_search_body_carries_configured_reasoning(self):
        reset_state()
        bodies: list[dict] = []

        async def capture(provider, models, body, api_key, deadline=None):
            bodies.append(body)
            return mock_response(200)

        with patch("llm._call_provider", side_effect=capture):
            asyncio.run(llm._llm_call("q", web_search=True))
        assert bodies[0]["reasoning"] == llm.CONFIG["search"]["reasoning"]
        assert llm.CONFIG["search"]["reasoning"] == {"enabled": False}

    @patch.dict("os.environ", FAKE_ENV)
    def test_non_search_body_has_no_reasoning_key(self):
        reset_state()
        bodies: list[dict] = []

        async def capture(provider, models, body, api_key, deadline=None):
            bodies.append(body)
            return mock_response(200)

        with patch("llm._call_provider", side_effect=capture):
            asyncio.run(llm._llm_call("q"))
        assert bodies and all("reasoning" not in b for b in bodies)

    @patch.dict("os.environ", FAKE_ENV)
    @patch("llm._check_openrouter_balance", AsyncMock(return_value=50.0))
    def test_truncated_empty_reply_names_the_token_budget(self):
        reset_state()
        truncated = {
            "choices": [{"message": {"content": ""}, "finish_reason": "length"}]
        }

        async def reply(provider, models, body, api_key, deadline=None):
            return mock_response(200, truncated)

        with patch("llm._call_provider", side_effect=reply):
            assert asyncio.run(llm._llm_call("q", web_search=True)) is None
        assert "max_tokens" in llm.describe_last_failure()


class TestHalfOpenBreaker:
    def _trip(self, name="t"):
        for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD):
            llm._record_failure(name)
        llm._circuit_state[name]["last_failure"] = (
            time.monotonic() - llm.CIRCUIT_COOLDOWN_SECONDS - 1
        )

    def test_probe_failure_retrips_immediately(self):
        self._trip()
        assert llm._circuit_open("t") is False  # the probe
        llm._record_failure("t")
        assert llm._circuit_open("t") is True

    def test_only_one_probe_at_a_time(self):
        self._trip()
        assert llm._circuit_open("t") is False
        assert llm._circuit_open("t") is True

    def test_probe_success_closes(self):
        self._trip()
        assert llm._circuit_open("t") is False
        llm._record_success("t")
        assert llm._circuit_open("t") is False
        llm._record_failure("t")
        assert llm._circuit_open("t") is False  # needs N fresh failures


class TestLowUptimeClock:
    def _fake_time(self, monkeypatch):
        from types import SimpleNamespace

        fake = SimpleNamespace(monotonic=lambda: 5.0, time=time.time)
        monkeypatch.setattr(llm, "time", fake)
        monkeypatch.setattr(heartbeat, "time", fake)

    def test_proactive_due_on_fresh_host(self, monkeypatch):
        self._fake_time(monkeypatch)
        assert heartbeat._proactive_ready("never_ran") is True

    def test_notification_not_debounced_on_fresh_host(self, monkeypatch):
        self._fake_time(monkeypatch)
        assert llm._alert_due("fresh-tier") is True

    @patch.dict("os.environ", FAKE_ENV)
    def test_balance_checked_on_fresh_host(self, monkeypatch):
        self._fake_time(monkeypatch)
        calls = {"n": 0}

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, *a, **k):
                calls["n"] += 1
                return httpx.Response(
                    200, json={"data": {"total_credits": 20, "total_usage": 5}}
                )

        monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
        assert asyncio.run(llm._check_openrouter_balance()) == 15.0
        assert calls["n"] == 1


class TestTierSnapshot:
    """Status displays must never claim the half-open probe. GET /tier is
    polled by a dashboard; claiming the probe there kept a tripped tier from
    ever getting the real request that would close it."""

    def _trip_past_cooldown(self, name):
        llm._circuit_state[name] = {
            "failures": llm.CIRCUIT_FAILURE_THRESHOLD,
            "last_failure": time.monotonic() - llm.CIRCUIT_COOLDOWN_SECONDS - 1,
        }

    def test_snapshot_does_not_claim_probe(self):
        import llm

        name = llm.CONFIG["tiers"][0]["name"]
        self._trip_past_cooldown(name)
        llm.tier_snapshot()
        assert "probe_at" not in llm._circuit_state[name]

    def test_snapshot_markers(self):
        import llm

        tiers = llm.CONFIG["tiers"]
        llm._circuit_state[tiers[0]["name"]] = {
            "failures": llm.CIRCUIT_FAILURE_THRESHOLD,
            "last_failure": time.monotonic(),
        }
        llm._last_tier_used = tiers[1]["name"]
        snap = {t["name"]: t["status"] for t in llm.tier_snapshot()}
        assert snap[tiers[0]["name"]] == "TRIPPED"
        assert snap[tiers[1]["name"]] == "ACTIVE"
        assert all(t["description"] for t in llm.tier_snapshot())

    def test_get_tier_route_does_not_claim_probe(self, client):
        import llm

        name = llm.CONFIG["tiers"][0]["name"]
        self._trip_past_cooldown(name)
        with patch("llm._check_openrouter_balance", return_value=None):
            assert client.get("/tier").status_code == 200
        assert "probe_at" not in llm._circuit_state[name]
