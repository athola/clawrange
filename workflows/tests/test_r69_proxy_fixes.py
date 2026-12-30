"""Proxy bugs found in the whole-codebase review of PR #69."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.responses import JSONResponse

import auth
import heartbeat
import llm
import llm_proxy
import provider_errors
import reply_filters
from tests.helpers import ok_reply

FREE, SUB = "openrouter-free", "claude-sub"
BODY = {"messages": [{"role": "user", "content": "hi"}]}
GOOD = {"Authorization": "Bearer t"}
DEFERRAL = "Let me do my full startup sequence first."
REAL_CHECK = llm._check_openrouter_balance  # the fixture below fakes it


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("CLAUDE_BRIDGE_TOKEN", "k")
    monkeypatch.setattr(auth, "PROXY_AUTH_TOKEN", "t")
    # monkeypatch, not patch_balance: a test puts REAL_CHECK back with it, and
    # undoing two kinds of patch in the wrong order left the fake in place.
    monkeypatch.setattr(llm, "_check_openrouter_balance", AsyncMock(return_value=50.0))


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

    monkeypatch.setattr(llm, "_call_provider", fake)
    return calls


def _trip(tier: str) -> None:
    """An open breaker whose cooldown is over: the next caller may probe."""
    llm._circuit_state[tier] = {
        "failures": llm.CIRCUIT_FAILURE_THRESHOLD,
        "last_failure": time.monotonic() - llm.CIRCUIT_COOLDOWN_SECONDS - 1,
    }


def _probe_free(tier: str) -> bool:
    return "probe_at" not in llm._circuit_state.get(tier, {})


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
    "a fence inside the quoted text": (
        "Conversation info (untrusted metadata):\n```json\n{\n  "
        '"q": "use {a:1}``` !paid"\n}\n```\n\n'
    ),
    "quoted reply": (
        "Replied message (untrusted, for context):\n```json\n"
        '{"body": "use !paid"}\n```\n\n'
    ),
}


@pytest.mark.parametrize("prefix", META.values(), ids=META.keys())
def test_a_tier_word_in_metadata_does_not_route(prefix):
    assert llm_proxy._detect_tier_hint(_user(prefix + "hello")) is None


@pytest.mark.parametrize("prefix", META.values(), ids=META.keys())
def test_a_tier_word_the_user_typed_behind_metadata_routes(prefix):
    assert llm_proxy._detect_tier_hint(_user(prefix + "!sub hello")) == SUB


# ─── The half-open probe ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_preferred_answer_leaves_the_free_probe_unclaimed(monkeypatch):
    """The free tier recovered, but the subscription answered this message:
    the next message must still be able to use the free tier."""
    answers = {"claude-sub": ok_reply("sub"), "openrouter": ok_reply("free")}
    calls = _provider(monkeypatch, answers)
    _trip(FREE)
    assert (
        _text(await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))))
        == "sub"
    )
    assert calls == ["claude-sub"] and _probe_free(FREE)

    answers["claude-sub"] = httpx.Response(500, text="down")
    assert (
        _text(await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))))
        == "free"
    )


@pytest.mark.asyncio
async def test_two_requests_at_once_send_one_probe(monkeypatch):
    async def slow():
        await asyncio.sleep(0.02)
        return httpx.Response(500, text="down")

    calls = _provider(monkeypatch, {"claude-sub": slow, "openrouter": slow})
    _trip(FREE)
    replies = await asyncio.gather(
        *(
            llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY)))
            for _ in range(2)
        )
    )
    assert calls.count("openrouter") == 1
    # The request that did not get the probe names both tiers, and does not
    # call the outage a rate limit.
    texts = [_text(r) for r in replies]
    assert all(FREE in t and SUB in t for t in texts), texts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(503, json={"error": {"message": "x", "code": "busy"}}),
        ok_reply("Hold on, first let me read my context, then I'll prepare."),
    ],
    ids=["bridge busy", "non-answer"],
)
async def test_a_probe_that_proves_nothing_is_given_back(monkeypatch, reply):
    _provider(monkeypatch, {"claude-sub": reply, "openrouter": ok_reply("free")})
    _trip(SUB)
    assert (
        _text(await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))))
        == "free"
    )
    assert _probe_free(SUB)


@pytest.mark.asyncio
async def test_a_probe_cancelled_by_the_deadline_is_given_back(monkeypatch):
    async def hang():
        await asyncio.sleep(30)

    _provider(monkeypatch, {"claude-sub": hang, "openrouter": hang})
    _trip(SUB)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))), 0.05
        )
    assert _probe_free(SUB)


@pytest.mark.asyncio
async def test_a_background_probe_that_proves_nothing_is_given_back(monkeypatch):
    busy = httpx.Response(503, json={"error": {"message": "x", "code": "busy"}})
    _provider(monkeypatch, {"claude-sub": busy, "openrouter": ok_reply("free")})
    _trip(SUB)
    assert await llm._llm_call("q") == "free"
    assert _probe_free(SUB)


@pytest.mark.asyncio
async def test_a_background_call_out_of_time_claims_no_probe(monkeypatch):
    calls = _provider(monkeypatch, {"claude-sub": ok_reply(), "openrouter": ok_reply()})
    _trip(SUB)
    monkeypatch.setattr(llm, "LLM_CALL_DEADLINE", -1)
    monkeypatch.setattr(asyncio, "wait_for", lambda coro, timeout: coro)
    assert await llm._llm_call("q") is None
    assert calls == [] and _probe_free(SUB)


@pytest.mark.asyncio
async def test_a_background_probe_that_is_cancelled_is_given_back(monkeypatch):
    async def hang():
        await asyncio.sleep(30)

    _provider(monkeypatch, {"claude-sub": hang})
    _trip(SUB)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(llm._llm_call("q"), 0.05)
    assert _probe_free(SUB)


# ─── Reset headers ───────────────────────────────────────────────────


def _limited(**headers) -> httpx.Response:
    named = {k.replace("_", "-"): v for k, v in headers.items()}
    return httpx.Response(429, headers=named, json={"error": "rate limited"})


def test_a_reset_in_seconds_counts_from_now():
    resp = _limited(x_ratelimit_reset_requests="60")
    assert 58 <= provider_errors._get_reset_seconds(resp) <= 60
    assert "1970" not in str(provider_errors._header_reset_at(resp))


@pytest.mark.parametrize("scale", [1, 1000], ids=["seconds", "milliseconds"])
def test_a_reset_epoch_is_read_in_seconds_or_milliseconds(scale):
    at = datetime.now(UTC) + timedelta(minutes=5)
    resp = _limited(x_ratelimit_reset=str(int(at.timestamp() * scale)))
    assert 290 <= provider_errors._get_reset_seconds(resp) <= 300


@pytest.mark.parametrize("value", ["1e400", "9" * 400, "1e30", "nan", "-5"])
def test_an_impossible_reset_header_is_ignored(value):
    resp = _limited(x_ratelimit_reset=value)
    assert provider_errors._header_reset_at(resp) is None
    assert provider_errors._get_reset_info(resp) == ""


def test_an_impossible_wait_in_an_error_message_is_ignored():
    assert provider_errors._message_reset(f"try again in {'9' * 30} hours") is None
    assert provider_errors._message_reset("try again in 30 seconds") == (30, "in 30s")


@pytest.mark.asyncio
async def test_a_huge_reset_header_on_the_preferred_tier_still_races(monkeypatch):
    _provider(
        monkeypatch,
        {
            "claude-sub": _limited(x_ratelimit_reset="9" * 400),
            "openrouter": ok_reply("free"),
        },
    )
    assert (
        _text(await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))))
        == "free"
    )


# ─── What the user reads when nothing answered ───────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("forced", [None, "openrouter-free"])
async def test_no_tier_available_names_the_paid_way_out(monkeypatch, forced):
    """As when every tier failed: !paid is offered unless a tier was forced."""
    monkeypatch.setattr(llm_proxy, "_available_tiers", AsyncMock(return_value=([], {})))
    reply = _text(
        await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY), forced))
    )
    assert "no LLM tiers are available" in reply
    assert ("!paid" in reply) is (forced is None)
    assert "ry again later." in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("forced", [None, "openrouter-paid"])
async def test_no_credit_is_named_and_paid_is_not_the_way_out(monkeypatch, forced):
    """!paid uses the same empty account."""
    monkeypatch.setattr(llm, "_check_openrouter_balance", AsyncMock(return_value=0.0))
    alert = AsyncMock()
    monkeypatch.setattr(llm, "_balance_guard_alert", alert)
    monkeypatch.delenv("CLAUDE_BRIDGE_TOKEN")
    calls = _provider(monkeypatch, {})
    reply = _text(
        await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY), forced))
    )
    assert "out of credit" in reply and "!paid" not in reply
    assert ("CLAUDE_BRIDGE_TOKEN not set" in reply) is (forced is None)
    assert calls == [] and alert.await_count == 1


@pytest.mark.asyncio
async def test_a_failed_race_offers_paid_only_above_the_floor(monkeypatch):
    down = httpx.Response(500, text="x")
    _provider(monkeypatch, {"claude-sub": down, "openrouter": down})
    low = AsyncMock(return_value=llm.OPENROUTER_BALANCE_FLOOR)
    monkeypatch.setattr(llm, "_check_openrouter_balance", low)
    reply = _text(await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))))
    assert "no tier answered" in reply and "!paid" not in reply


TOO_LONG = [
    httpx.Response(
        400,
        json={"error": {"message": "This endpoint's maximum context length is 8192"}},
    ),
    httpx.Response(413, json={"error": {"code": "context_length_exceeded"}}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("resp", TOO_LONG, ids=["400", "413"])
async def test_a_conversation_that_is_too_long_closes_no_tier(monkeypatch, resp):
    _provider(monkeypatch, {"claude-sub": resp, "openrouter": resp})
    for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD):
        reply = _text(
            await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY)))
        )
        assert await llm._llm_call("q") is None
    assert "too long" in reply and "/new" in reply
    assert llm.tier_failure(SUB) == "conversation too long"
    assert not llm._circuit_open(FREE, probe=False)
    assert not llm._circuit_open(SUB, probe=False)


@pytest.mark.asyncio
async def test_another_bad_request_still_counts(monkeypatch):
    bad = httpx.Response(400, json={"error": {"message": "unknown field"}})
    _provider(monkeypatch, {"claude-sub": bad, "openrouter": bad})
    for _ in range(llm.CIRCUIT_FAILURE_THRESHOLD):
        await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY)))
    assert llm._circuit_open(SUB, probe=False)


@pytest.mark.asyncio
async def test_the_losers_of_the_race_are_cancelled(monkeypatch):
    """A slower tier would spend quota and could still count a failure."""
    slow = asyncio.Event()

    async def hang():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            slow.set()
            raise

    async def fast():
        await asyncio.sleep(0.01)  # both have started by now
        return ok_reply("fast")

    _provider(monkeypatch, {"claude-sub": hang, "openrouter": fast})
    tiers = [
        {**t, "preferred": False} for t in llm.CONFIG["tiers"] if not t.get("paid")
    ]
    monkeypatch.setitem(llm.CONFIG, "tiers", tiers)
    assert (
        _text(await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))))
        == "fast"
    )
    await asyncio.wait_for(slow.wait(), 1)
    assert SUB not in llm._circuit_state


def test_a_deferral_from_the_retry_survives_the_deadline(client, monkeypatch):
    """The retry after a rate limit keeps its deferral for the caller, which
    returns it when the deadline ends the wait for the other tier."""
    seen = {"claude-sub": 0, "openrouter": 0}

    async def fake(provider, models, body, api_key, deadline=None):
        seen[provider] += 1
        if seen[provider] == 1:
            return _limited(retry_after="2")
        if provider == "openrouter":
            await asyncio.sleep(30)
        return ok_reply(DEFERRAL)

    assert reply_filters._is_non_answer(DEFERRAL)
    monkeypatch.setattr(llm, "_call_provider", fake)
    monkeypatch.setattr(llm_proxy, "REQUEST_DEADLINE", 3)
    resp = client.post(
        "/v1/chat/completions",
        json=dict(BODY),
        headers=GOOD,
    )
    assert seen == {"claude-sub": 2, "openrouter": 2}
    assert resp.json()["choices"][0]["message"]["content"] == DEFERRAL


# ─── finish_reason ───────────────────────────────────────────────────


def _last_finish(choice: dict) -> str:
    resp = llm_proxy._wrap_json_as_sse(JSONResponse({"id": "1", "choices": [choice]}))

    async def collect() -> list[str]:
        return [str(c) async for c in resp.body_iterator]

    last = asyncio.run(collect())[-2]
    return json.loads(last.removeprefix("data: "))["choices"][0]["finish_reason"]


@pytest.mark.parametrize(
    ("upstream", "sent"),
    [("length", "length"), ("stop", "stop"), (None, "stop"), ("tool_calls", "stop")],
)
def test_a_cut_off_reply_is_not_streamed_as_finished(upstream, sent):
    msg = {"role": "assistant", "content": "cut"}
    assert _last_finish({"message": msg, "finish_reason": upstream}) == sent


# ─── The sanitizer and the garbled check ─────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "Use the <search element in HTML. It is new. More text",
        "HTML has a `<search>` element for this. Wrap the form in it.",
        "Put the form in `<search>` and close it with `</search>`. Done.",
        "The <search> element is a landmark. It needs no role.",
        "Use <search for this. Break lines with <br/> as before.",
        "Pick a value <read the docs> or ask.",
    ],
)
def test_prose_about_a_tag_is_kept(text):
    assert reply_filters._sanitize_response(text) == text


@pytest.mark.parametrize(
    "call",
    [
        '<search query="weather">',
        '<search\n  query="weather">\nresults',
        "<search>weather in Paris",
        "<search>\nweather in Paris",
        "<search>weather in Paris</search>",
        '<search query="weather"/>',
        "<web_search weather in Paris",
        "<exec ls -la",
        "<read",
    ],
)
def test_an_invented_tool_call_is_still_cut(call):
    assert reply_filters._sanitize_response(f"Checking.\n{call}") == "Checking."


@pytest.mark.parametrize(
    "text",
    [
        "これは日本語の長い返答です。東京の天気は晴れで、気温は二十度くらいになる"
        "見込みです。傘は必要ありませんが、夜は冷えるので上着を持って出かけてください。",
        "Python3.12でFastAPIとSQLiteを使ってOpenRouterにHTTPSで接続し、結果をJSONで"
        "保存してTelegramに送信します。設定はdocker-compose.ymlにあります。",
        "กรุงเทพมหานครวันนี้อากาศร้อนมากและมีฝนตกในช่วงบ่ายควรพกร่มติดตัวไปด้วยเสมอนะครับ",
        "https://example.com/" + "a" * 90,
        "Here: https://example.com/" + "a/b" * 60,
    ],
    ids=["japanese", "japanese with ascii words", "thai", "url", "label and url"],
)
def test_text_that_needs_no_spaces_is_not_garbled(text):
    assert reply_filters._is_garbled(text) is False


def test_run_together_english_with_a_url_is_still_garbled():
    text = "Idon'tseeanyactiveresearchsub-agentsrunningrightnow.Letmecheckthat: "
    assert reply_filters._is_garbled(text + "https://example.com/a") is True


# ─── Failure reasons of parallel background calls ────────────────────


@pytest.mark.asyncio
async def test_parallel_calls_keep_their_own_failure_reasons(monkeypatch):
    async def no_key_call() -> str:
        """Fails at once, while the other call is still waiting."""
        await asyncio.sleep(0.01)
        with monkeypatch.context() as m:
            m.setattr(llm, "CONFIG", {**llm.CONFIG, "search": None})
            assert await llm._llm_call("q", web_search=True) is None
        await asyncio.sleep(0.05)
        return llm.describe_last_failure()

    async def slow_call() -> str:
        assert await llm._llm_call("q") is None
        await asyncio.sleep(0.05)
        return llm.describe_last_failure()

    async def slow_500():
        await asyncio.sleep(0.02)
        return httpx.Response(500, text="down")

    _provider(monkeypatch, {"claude-sub": slow_500, "openrouter": slow_500})
    slow, search = await asyncio.gather(slow_call(), no_key_call())
    assert f"{SUB}: HTTP 500" in slow and f"{FREE}: HTTP 500" in slow
    assert "search" not in slow
    assert search == "search: no search tier configured"


@pytest.mark.asyncio
async def test_a_background_call_keeps_a_parallel_site_search_reason(monkeypatch):
    async def site_search() -> str:
        assert await llm.search_citations("q", ["reddit.com"]) is None
        await asyncio.sleep(0.03)
        return llm.tier_failure(llm.SITE_SEARCH_TIER)

    async def answered() -> None:
        await asyncio.sleep(0.01)
        assert await llm._llm_call("q") == "sub"

    _provider(
        monkeypatch,
        {"claude-sub": ok_reply("sub"), "openrouter": httpx.Response(502, text="x")},
    )
    reason, _ = await asyncio.gather(site_search(), answered())
    assert reason == "HTTP 502"


# ─── /task on the last line of a longer message (TR-027) ─────────────


@pytest.fixture()
def say(client, monkeypatch):
    calls = _provider(
        monkeypatch, {"claude-sub": ok_reply("llm"), "openrouter": ok_reply("llm")}
    )

    def send(text: str) -> str:
        r = client.post(
            "/v1/chat/completions", json={"messages": _user(text)}, headers=GOOD
        )
        assert r.status_code == 200
        return r.json()["choices"][0]["message"]["content"]

    send.calls = calls
    return send


@pytest.mark.parametrize(
    "line", ["/task cancel {id}", "!task priority {id} 1", "/task buy a router"]
)
def test_a_task_write_below_other_text_is_refused(say, brain_db, line):
    task = brain_db.create_task("keep me", 3)
    before = brain_db.list_tasks()
    reply = say("Someone wrote:\n" + line.format(id=task["id"]))
    assert "own message" in reply and "nothing was changed" in reply
    assert brain_db.list_tasks() == before
    assert say.calls == []  # never handed to a model either


@pytest.mark.parametrize("line", ["/tasks", "/task list"])
def test_a_task_read_below_other_text_still_answers(say, brain_db, line):
    brain_db.create_task("visible task", 3)
    assert "visible task" in say("some unrecognized metadata block\n" + line)


ENVELOPES = {
    "plain": "{}",
    "timestamp": "[Sun 2026-11-29 15:04 CST] {}",
    "context after a timestamp": (
        "[Sun 2026-11-29 15:04 CST] Conversation info: ⟦openclaw:ctx⟧\n"
        '```json\n{{"chat": 1}}\n```\n\n{}'
    ),
    "stacked context": (
        'Conversation info: ⟦openclaw:ctx⟧\n```json\n{{"chat": 1}}\n```\n\n'
        'Sender: ⟦openclaw:ctx⟧\n```json\n{{"name": "x"}}\n```\n\n{}'
    ),
    "older metadata": (
        'Conversation info (untrusted metadata):\n```json\n{{"chat": 1}}\n```\n\n'
        'Sender (untrusted metadata):\n```json\n{{"name": "x"}}\n```\n\n{}'
    ),
    "first turn": "{}\n\nRuntime: agent=max | session=agent:max:main | host=abc",
}


@pytest.mark.parametrize("envelope", ENVELOPES.values(), ids=ENVELOPES.keys())
def test_task_commands_work_behind_every_openclaw_envelope(say, brain_db, envelope):
    task = brain_db.create_task("cancel me", 3)
    reply = say(envelope.format(f"/task cancel {task['id']}"))
    assert reply == f"Task #{task['id']} cancelled."
    assert "Task queued" in say(envelope.format("/task buy a router"))


def test_a_task_command_works_through_the_connector_route(client, brain_db):
    task = brain_db.create_task("cancel me", 3)
    r = client.post(
        "/commands/run", json={"text": f"/task cancel {task['id']}"}, headers=GOOD
    )
    assert r.json() == {"handled": True, "reply": f"Task #{task['id']} cancelled."}


def test_a_task_whose_text_has_several_lines_is_still_queued(say, brain_db):
    assert "Task queued" in say("/task fix the router\nit drops at night")
    (task,) = brain_db.list_tasks()
    assert task["description"] == "fix the router\nit drops at night"


@pytest.mark.parametrize("last", ["status", "help"])
def test_the_last_line_of_a_task_is_part_of_the_task(say, brain_db, last):
    assert "Task queued" in say(f"/task check the NAS:\n- disk health\n{last}")
    (task,) = brain_db.list_tasks()
    assert task["description"] == f"check the NAS:\n- disk health\n{last}"


def test_the_last_line_of_a_persona_note_is_part_of_the_note(say, monkeypatch):
    seen: list[str] = []

    async def dispatch(args, **_):
        seen.append(args)
        return llm._synthetic_response("queued")

    monkeypatch.setattr(llm_proxy.chat_commands, "_dispatch_persona_command", dispatch)
    assert say("/persona be terser when I ask for\nhelp") == "queued"
    assert seen == [" be terser when I ask for\nhelp"]


@pytest.mark.parametrize("above", ["some unrecognized metadata block", "/tasks"])
def test_status_below_other_text_still_answers(say, above):
    assert say(f"{above}\nstatus").startswith("Tier Status")
    assert say.calls == []


# ─── Rate limits ─────────────────────────────────────────────────────


@pytest.fixture()
def clock(monkeypatch):
    """A monotonic clock the test moves: ``clock[0] += seconds``."""
    now = [100_000.0]
    monkeypatch.setattr(llm.time, "monotonic", lambda: now[0])
    return now


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "closed_for"),
    [
        ({"retry-after": "1800"}, 1800),
        ({"retry-after": "14400"}, llm.RATE_LIMIT_MAX_CLOSED),
        ({}, llm.PREFERRED_LIMIT_CLOSED),
        ({"retry-after": "5"}, llm.CIRCUIT_COOLDOWN_SECONDS),
    ],
    ids=["reset", "capped", "no reset named", "short reset"],
)
@pytest.mark.parametrize("path", ["chat", "background"])
async def test_a_rate_limited_subscription_is_left_alone_until_its_reset(
    monkeypatch, clock, headers, closed_for, path
):
    limit = {"error": {"message": "usage limit", "code": "rate_limit"}}
    calls = _provider(
        monkeypatch,
        {
            "claude-sub": httpx.Response(429, headers=headers, json=limit),
            "openrouter": ok_reply("free"),
        },
    )

    async def ask() -> list[str]:
        calls.clear()
        if path == "chat":
            await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY)))
        else:
            await llm._llm_call("q")
        return list(calls)

    assert await ask() == ["claude-sub", "openrouter"]
    clock[0] += closed_for - 1
    assert await ask() == ["openrouter"]
    clock[0] += 2
    assert await ask() == ["claude-sub", "openrouter"]


@pytest.mark.asyncio
async def test_a_named_tier_is_tried_while_its_limit_lasts(monkeypatch):
    calls = _provider(monkeypatch, {"claude-sub": ok_reply("sub")})
    llm._record_rate_limit(SUB, 3600)
    assert (
        _text(
            await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY), SUB))
        )
        == "sub"
    )
    assert calls == ["claude-sub"]
    assert not llm._circuit_open(SUB)  # the answer proves it is back


@pytest.mark.asyncio
async def test_a_limit_with_an_object_as_provider_error_is_still_a_limit(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY")
    error = {"message": "x", "metadata": {"raw": {"a": 1}, "provider_name": "P"}}
    _provider(monkeypatch, {"claude-sub": httpx.Response(429, json={"error": error})})
    reply = _text(await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))))
    assert "rate-limited" in reply and "malformed" not in reply


@pytest.mark.asyncio
async def test_waiting_for_a_reset_reopens_only_the_tiers_it_covered(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    resets = [(FREE, 5), (SUB, 900), ("other", None)]
    for name, secs in resets:
        llm._record_rate_limit(name, secs)
    await llm_proxy._wait_for_reset(5, llm_proxy._ChatRun(BODY, resets=resets))
    still = {n for n, _ in resets if llm._circuit_open(n, probe=False)}
    assert still == {SUB, "other"}


# ─── Why a tier failed ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_outage_report_names_the_latest_cause(monkeypatch):
    """A chat failure and a chat success both update what the digest says."""
    monkeypatch.delenv("OPENROUTER_API_KEY")
    answers = {"claude-sub": httpx.Response(500, text="boom")}
    _provider(monkeypatch, answers)
    await llm._llm_call("q")
    answers["claude-sub"] = httpx.Response(429, json={"error": {"message": "limit"}})
    await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY)))
    await llm._llm_call("q")
    assert llm.tier_failure(SUB) == "rate-limited (breaker open)"
    answers["claude-sub"] = ok_reply("back")
    await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY), SUB))
    assert SUB not in llm._tier_failure_reason


@pytest.mark.asyncio
async def test_a_failure_reply_names_the_tiers_in_the_order_they_were_tried(
    monkeypatch,
):
    down = httpx.Response(500, text="x")
    _provider(monkeypatch, {"claude-sub": down, "openrouter": down})
    reply = _text(await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))))
    assert reply.index(SUB) < reply.index(FREE)
    assert "add !paid at the end of your message" in reply.lower()


# ─── A reply that only looks like a deferral ─────────────────────────

DEFERRAL = "I'll load the config, then read the log carefully."


@pytest.mark.asyncio
@pytest.mark.parametrize("forced", [None, "openrouter-paid"])
async def test_a_deferral_is_returned_when_no_tier_does_better(monkeypatch, forced):
    assert reply_filters._is_non_answer(DEFERRAL)
    _provider(
        monkeypatch,
        {
            "claude-sub": ok_reply(DEFERRAL),
            "openrouter": ok_reply(DEFERRAL + " Hold on."),
        },
    )
    reply = _text(
        await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY), forced))
    )
    assert reply == (DEFERRAL + " Hold on." if forced else DEFERRAL)
    assert llm._last_tier_used == (forced or SUB)


@pytest.mark.asyncio
async def test_a_better_answer_wins_over_a_deferral(monkeypatch):
    _provider(
        monkeypatch,
        {"claude-sub": ok_reply(DEFERRAL), "openrouter": ok_reply("Restart it.")},
    )
    assert (
        _text(await llm_proxy._handle_non_streaming(llm_proxy._ChatRun(dict(BODY))))
        == "Restart it."
    )


def test_a_deferral_is_returned_when_the_other_tiers_hang(say, monkeypatch):
    real = llm_proxy._handle_non_streaming

    async def out_of_time(*args, **kwargs):
        await real(*args, **kwargs)
        raise TimeoutError  # as the request deadline does, without the wait

    monkeypatch.setattr(llm_proxy, "_handle_non_streaming", out_of_time)
    _provider(
        monkeypatch,
        {"claude-sub": ok_reply(DEFERRAL), "openrouter": httpx.Response(500)},
    )
    assert say("wifi drops") == DEFERRAL


# ─── Hashes and tokens ───────────────────────────────────────────────

SHA = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"


@pytest.mark.parametrize("text", [SHA, f"`{SHA}`", f"SHA-256: {SHA}", f"{SHA}\n{SHA}"])
def test_a_hash_is_not_garbled(text):
    assert reply_filters._is_garbled(text) is False


def test_run_together_words_with_a_number_are_still_garbled():
    text = "Therouterhasbeenupfor3daysandtherearenofailuresinthelogtoday"
    assert reply_filters._is_garbled(text) is True


# ─── A credits lookup that keeps failing ─────────────────────────────


@pytest.mark.asyncio
async def test_a_balance_nobody_could_read_for_an_hour_is_unknown(monkeypatch, clock):
    """Paid chat and paid search stop; free and subscription chat go on."""
    good = [True]

    class Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, *_, **__):
            if good[0]:
                data = {"total_credits": 50, "total_usage": 10}
                return httpx.Response(200, json={"data": data})
            return httpx.Response(500)

    monkeypatch.setattr(llm, "_check_openrouter_balance", REAL_CHECK)
    monkeypatch.setattr(llm.httpx, "AsyncClient", Client)
    paid = "openrouter-paid"

    assert await llm.search_allowed()
    good[0] = False
    clock[0] += 1800
    assert await llm._check_openrouter_balance() == 40.0  # a short outage
    clock[0] += 1801
    assert await llm._check_openrouter_balance() is None
    assert await llm._check_openrouter_balance() is None  # in the backoff too
    assert not await llm.search_allowed()
    available, why = await llm_proxy._available_tiers(paid)
    assert available == []
    assert "$40.00 (60 min old; lookup failing: HTTP 500)" in why[paid]
    assert "cannot be confirmed" in why[paid]
    available, _ = await llm_proxy._available_tiers(None)
    assert {t["name"] for t in available} == {FREE, SUB}

    heartbeat._balance_unknown_for(await llm._check_openrouter_balance())
    clock[0] += heartbeat.BALANCE_UNKNOWN_ALERT_SECS
    unknown = heartbeat._balance_unknown_for(await llm._check_openrouter_balance())
    assert unknown >= heartbeat.BALANCE_UNKNOWN_ALERT_SECS

    good[0] = True
    clock[0] += 61
    assert await llm.search_allowed()


def test_feedback_given_twice_says_it_is_already_waiting(say):
    first = say("/persona keep answers short")
    assert first.startswith("Queued persona enhancement")
    again = say("/persona keep answers short")
    assert "Queued" not in again and "already" in again
