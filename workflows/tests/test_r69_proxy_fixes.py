"""Proxy bugs found in the whole-codebase review of PR #69."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.responses import JSONResponse

import llm_proxy
from tests.helpers import ok_reply, patch_balance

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
    assert _text(await llm_proxy._handle_non_streaming(dict(BODY))) == "sub"
    assert calls == ["claude-sub"] and _probe_free(FREE)

    answers["claude-sub"] = httpx.Response(500, text="down")
    assert _text(await llm_proxy._handle_non_streaming(dict(BODY))) == "free"


@pytest.mark.asyncio
async def test_two_requests_at_once_send_one_probe(monkeypatch):
    async def slow():
        await asyncio.sleep(0.02)
        return httpx.Response(500, text="down")

    calls = _provider(monkeypatch, {"claude-sub": slow, "openrouter": slow})
    _trip(FREE)
    replies = await asyncio.gather(
        *(llm_proxy._handle_non_streaming(dict(BODY)) for _ in range(2))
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
    assert _text(await llm_proxy._handle_non_streaming(dict(BODY))) == "free"
    assert _probe_free(SUB)


@pytest.mark.asyncio
async def test_a_probe_cancelled_by_the_deadline_is_given_back(monkeypatch):
    async def hang():
        await asyncio.sleep(30)

    _provider(monkeypatch, {"claude-sub": hang, "openrouter": hang})
    _trip(SUB)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(llm_proxy._handle_non_streaming(dict(BODY)), 0.05)
    assert _probe_free(SUB)


@pytest.mark.asyncio
async def test_a_background_probe_that_proves_nothing_is_given_back(monkeypatch):
    busy = httpx.Response(503, json={"error": {"message": "x", "code": "busy"}})
    _provider(monkeypatch, {"claude-sub": busy, "openrouter": ok_reply("free")})
    _trip(SUB)
    assert await llm_proxy._llm_call("q") == "free"
    assert _probe_free(SUB)


@pytest.mark.asyncio
async def test_a_background_call_out_of_time_claims_no_probe(monkeypatch):
    calls = _provider(monkeypatch, {"claude-sub": ok_reply(), "openrouter": ok_reply()})
    _trip(SUB)
    monkeypatch.setattr(llm_proxy, "LLM_CALL_DEADLINE", -1)
    monkeypatch.setattr(asyncio, "wait_for", lambda coro, timeout: coro)
    assert await llm_proxy._llm_call("q") is None
    assert calls == [] and _probe_free(SUB)


# ─── Reset headers ───────────────────────────────────────────────────


def _limited(**headers) -> httpx.Response:
    named = {k.replace("_", "-"): v for k, v in headers.items()}
    return httpx.Response(429, headers=named, json={"error": "rate limited"})


def test_a_reset_in_seconds_counts_from_now():
    resp = _limited(x_ratelimit_reset_requests="60")
    assert 58 <= llm_proxy._get_reset_seconds(resp) <= 60
    assert "1970" not in str(llm_proxy._header_reset_at(resp))


@pytest.mark.parametrize("scale", [1, 1000], ids=["seconds", "milliseconds"])
def test_a_reset_epoch_is_read_in_seconds_or_milliseconds(scale):
    at = datetime.now(UTC) + timedelta(minutes=5)
    resp = _limited(x_ratelimit_reset=str(int(at.timestamp() * scale)))
    assert 290 <= llm_proxy._get_reset_seconds(resp) <= 300


@pytest.mark.parametrize("value", ["1e400", "9" * 400, "1e30", "nan", "-5"])
def test_an_impossible_reset_header_is_ignored(value):
    resp = _limited(x_ratelimit_reset=value)
    assert llm_proxy._header_reset_at(resp) is None
    assert llm_proxy._get_reset_info(resp) == ""


def test_an_impossible_wait_in_an_error_message_is_ignored():
    assert llm_proxy._message_reset(f"try again in {'9' * 30} hours") is None
    assert llm_proxy._message_reset("try again in 30 seconds") == (30, "in 30s")


@pytest.mark.asyncio
async def test_a_huge_reset_header_on_the_preferred_tier_still_races(monkeypatch):
    _provider(
        monkeypatch,
        {
            "claude-sub": _limited(x_ratelimit_reset="9" * 400),
            "openrouter": ok_reply("free"),
        },
    )
    assert _text(await llm_proxy._handle_non_streaming(dict(BODY))) == "free"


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
    assert llm_proxy._sanitize_response(text) == text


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
    assert llm_proxy._sanitize_response(f"Checking.\n{call}") == "Checking."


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
    assert llm_proxy._is_garbled(text) is False


def test_run_together_english_with_a_url_is_still_garbled():
    text = "Idon'tseeanyactiveresearchsub-agentsrunningrightnow.Letmecheckthat: "
    assert llm_proxy._is_garbled(text + "https://example.com/a") is True


# ─── Failure reasons of parallel background calls ────────────────────


@pytest.mark.asyncio
async def test_parallel_calls_keep_their_own_failure_reasons(monkeypatch):
    async def no_key_call() -> str:
        """Fails at once, while the other call is still waiting."""
        await asyncio.sleep(0.01)
        with monkeypatch.context() as m:
            m.setattr(llm_proxy, "CONFIG", {**llm_proxy.CONFIG, "search": None})
            assert await llm_proxy._llm_call("q", web_search=True) is None
        await asyncio.sleep(0.05)
        return llm_proxy.describe_last_failure()

    async def slow_call() -> str:
        assert await llm_proxy._llm_call("q") is None
        await asyncio.sleep(0.05)
        return llm_proxy.describe_last_failure()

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
        assert await llm_proxy.search_citations("q", ["reddit.com"]) is None
        await asyncio.sleep(0.03)
        return llm_proxy.tier_failure(llm_proxy.SITE_SEARCH_TIER)

    async def answered() -> None:
        await asyncio.sleep(0.01)
        assert await llm_proxy._llm_call("q") == "sub"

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
        return llm_proxy._synthetic_response("queued")

    monkeypatch.setattr(llm_proxy.chat_commands, "_dispatch_persona_command", dispatch)
    assert say("/persona be terser when I ask for\nhelp") == "queued"
    assert seen == [" be terser when I ask for\nhelp"]


@pytest.mark.parametrize("above", ["some unrecognized metadata block", "/tasks"])
def test_status_below_other_text_still_answers(say, above):
    assert say(f"{above}\nstatus").startswith("Tier Status")
    assert say.calls == []
