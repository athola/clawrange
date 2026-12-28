"""Proxy bugs found in the whole-codebase review of PR #69."""

import json
import time

import pytest
from fastapi.responses import JSONResponse

import llm_proxy
from tests.helpers import patch_balance

FREE, SUB = "openrouter-free", "claude-sub"
BODY = {"messages": [{"role": "user", "content": "hi"}]}
GOOD = {"Authorization": "Bearer t"}


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("CLAUDE_BRIDGE_TOKEN", "k")
    monkeypatch.setattr(llm_proxy, "PROXY_AUTH_TOKEN", "t")
    with patch_balance(50.0):
        yield


def _user(text: str) -> list[dict]:
    return [{"role": "user", "content": text}]


def _text(resp: JSONResponse) -> str:
    return json.loads(bytes(resp.body))["choices"][0]["message"]["content"]


def _provider(monkeypatch, answers: dict):
    """Fake providers. ``answers[provider]`` is a response or an async
    callable returning one. Returns the list of providers called."""
    calls: list[str] = []

    async def fake(provider, models, body, api_key, deadline=None):
        calls.append(provider)
        answer = answers[provider]
        return await answer() if callable(answer) else answer

    monkeypatch.setattr(llm_proxy, "_call_provider", fake)
    return calls


def _trip(tier: str) -> None:
    """An open breaker whose cooldown is over: the next caller may probe."""
    llm_proxy._circuit_state[tier] = {
        "failures": llm_proxy.CIRCUIT_FAILURE_THRESHOLD,
        "last_failure": time.monotonic() - llm_proxy.CIRCUIT_COOLDOWN_SECONDS - 1,
    }


def _probe_free(tier: str) -> bool:
    return "probe_at" not in llm_proxy._circuit_state.get(tier, {})


# ─── !paid inside OpenClaw's metadata ────────────────────────────────


META = {
    "capitalised sender": (
        'Sender (untrusted metadata):\n```json\n{"name": "Al !paid"}\n```\n\n'
    ),
    "conversation info": (
        'Conversation info (untrusted metadata):\n```json\n{"quote": "use !paid now"}'
        "\n```\n\n"
    ),
    "2026.11 context": (
        'Conversation info: ⟦openclaw:ctx⟧\n```json\n{"quote": "a !claude b"}\n```\n\n'
    ),
    "stacked behind a timestamp": (
        "[Sun 2026-11-29 15:04 CST] Conversation info: ⟦openclaw:ctx⟧\n"
        '```json\n{"chat": 1}\n```\n\n'
        'Sender: ⟦openclaw:ctx⟧\n```json\n{"name": "Al !paid"}\n```\n\n'
    ),
}


@pytest.mark.parametrize("prefix", META.values(), ids=META.keys())
def test_a_tier_word_in_metadata_does_not_route(prefix):
    assert llm_proxy._detect_tier_hint(_user(prefix + "hello")) is None


@pytest.mark.parametrize("prefix", META.values(), ids=META.keys())
def test_a_tier_word_the_user_typed_behind_metadata_routes(prefix):
    assert llm_proxy._detect_tier_hint(_user(prefix + "!sub hello")) == SUB
