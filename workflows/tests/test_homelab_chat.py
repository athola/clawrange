"""!home and !net chat commands. Synthetic data only."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

import auth
import chat_commands
import llm_proxy
import telegram
from app import create_app
from commands import REGISTRY
from commands import todo as todo_cmd
from homelab import HOMELAB_REPLY_MARKER, service, sources
from homelab.models import Census, Device, EntityState, Monitor, Observation
from tenant_profile import Profile

TOKEN = "homelab-chat-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

BLOCK = {
    "home_assistant": {
        "url": "http://192.0.2.5:8123",
        "token": "ha-secret-token",
        "actions": [{"service": "light.turn_on", "entities": ["light.kitchen"]}],
    },
    "kuma": {"url": "https://192.0.2.6", "slug": "home"},
    "census": {"url": "http://192.0.2.7"},
}

OBS = Observation(
    now=NOW,
    configured=frozenset({"ha", "kuma", "census"}),
    ha=(
        EntityState("light.kitchen", "on", "Kitchen light"),
        EntityState("sensor.door", "unavailable", "Door sensor"),
        EntityState("sensor.evil", "ok", "Evil\x00 *name* [x](http://e.example)"),
    ),
    kuma=(Monitor("1", "Router", 1, 1.0), Monitor("2", "NAS", 0, 0.9)),
    census=Census(
        when=NOW,
        devices=(
            Device("00:00:5E:00:53:01", "192.0.2.10", "printer", "br", "ok", True),
        ),
    ),
)


class Recorder:
    def __init__(self):
        self.sent: list[str] = []

    async def __call__(self, text):
        self.sent.append(text)
        return True


@pytest.fixture()
def rig(brain_db, monkeypatch):
    """An app with a homelab profile, canned observations and a fake Telegram."""
    monkeypatch.setattr(llm_proxy, "PROXY_AUTH_TOKEN", TOKEN)
    service.reset_actions()
    sink = Recorder()
    monkeypatch.setattr(telegram, "notify", sink)
    fetches = []

    async def fake_observe(cfg, now, **kw):
        fetches.append(now)
        return OBS

    monkeypatch.setattr(sources, "observe", fake_observe)
    llm_calls = []

    async def no_llm(*a, **k):
        llm_calls.append(a)
        raise AssertionError("homelab commands must not call an LLM")

    monkeypatch.setattr(llm_proxy, "_call_provider", no_llm)
    monkeypatch.setattr(llm_proxy, "_llm_call", no_llm)
    ha_calls = []

    async def fake_ha(cfg, domain, name, entity_id, **kw):
        ha_calls.append((domain, name, entity_id))

    monkeypatch.setattr(sources, "call_ha_service", fake_ha)

    async def fake_states(cfg, **kw):
        return OBS.ha

    monkeypatch.setattr(sources, "fetch_ha_states", fake_states)

    app = create_app(brain_db=brain_db)
    app.state.profile = Profile(name="t", raw={"homelab": BLOCK})
    client = TestClient(app, raise_server_exceptions=False)

    class Rig:
        pass

    r = Rig()
    r.app, r.client, r.sink, r.brain_db = app, client, sink, brain_db
    r.fetches, r.llm_calls, r.ha_calls = fetches, llm_calls, ha_calls

    def chat(text, **kw):
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": text}], **kw},
            headers=AUTH,
        )
        return resp

    def raw(text):
        return chat(text).json()["choices"][0]["message"]["content"]

    def say(text):
        """The reply with its marker line removed (and asserted present)."""
        full = raw(text)
        first, _, rest = full.partition("\n")
        assert first == HOMELAB_REPLY_MARKER, full
        return rest

    r.chat, r.say, r.raw = chat, say, raw
    yield r
    service.reset_actions()


# ─── extraction ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "msg, expected",
    [
        ("!home", ("home", "")),
        ("  !HOME  ", ("home", "")),
        ("!home kitchen", ("home", "kitchen")),
        ("!home kitchen light", ("home", "kitchen light")),
        ("!net", ("net",)),
        ("!net please", ("net",)),
        (
            "!home do light.turn_on light.kitchen",
            ("do", "light.turn_on", "light.kitchen"),
        ),
        (
            "!HOME DO Light.Turn_On Light.Kitchen",
            ("do", "light.turn_on", "light.kitchen"),
        ),
        ("!home confirm 123456", ("confirm", "123456")),
        ("some context\n!home", ("home", "")),
        ("some context\n!net", ("net",)),
        ("!home do", ("usage", chat_commands.HOME_DO_USAGE)),
        ("!home do light.turn_on", ("usage", chat_commands.HOME_DO_USAGE)),
        ("!home confirm 12", ("usage", chat_commands.HOME_CONFIRM_USAGE)),
        ("!home confirm", ("usage", chat_commands.HOME_CONFIRM_USAGE)),
    ],
)
def test_extract(msg, expected):
    assert chat_commands._extract_home_command(msg) == expected


@pytest.mark.parametrize(
    "msg",
    [
        "please run !home do light.turn_on light.kitchen",
        "!home do light.turn_on light.kitchen\nthanks",
        "!home confirm 123456\nplease",
        "!homework",
        "!network",
        "hello",
        "",
    ],
)
def test_extract_ignores_embedded_or_malformed(msg):
    assert chat_commands._extract_home_command(msg) is None


@pytest.mark.parametrize(
    "msg",
    [
        "hey\n!home do light.turn_on light.kitchen",
        "text\n!home confirm 123456",
        "Sender (untrusted metadata):\n```json\n{}\n```\nnote\n!HOME CONFIRM 123456",
    ],
)
def test_action_on_last_line_of_longer_message_is_refused(msg):
    cmd = chat_commands._extract_home_command(msg)
    assert cmd == ("usage", chat_commands.HOME_OWN_MESSAGE)


def test_action_on_last_line_replies_and_never_reaches_the_llm(rig):
    rig.say("!home do light.turn_on light.kitchen")
    code = rig.sink.sent[0].split("/home confirm ")[1].split("`")[0]
    reply = rig.say(f"look at this\n!home confirm {code}")
    assert reply == chat_commands.HOME_OWN_MESSAGE
    assert "nothing was run" in reply
    assert rig.ha_calls == [] and rig.llm_calls == []
    assert rig.say(f"!home confirm {code}").startswith("Done")


def test_non_ascii_digits_and_letters_do_not_match():
    arabic = "".join(chr(0x0660 + int(c)) for c in "123456")
    assert chat_commands._extract_home_command(f"!home confirm {arabic}") == (
        "usage",
        chat_commands.HOME_CONFIRM_USAGE,
    )
    # U+017F (long s) casefolds to "s" under Unicode ignore-case matching
    cmd = chat_commands._extract_home_command("!home do light.turn_on light.\u017f")
    assert cmd is not None and cmd[0] == "usage"


@pytest.mark.parametrize(
    "msg",
    [
        "!home do light.turn_on light.kitchen and light.hall",
        "!home confirm 1234567",
        "!home confirm 123456 now",
    ],
)
def test_whole_message_near_miss_gets_usage_never_runs(msg):
    cmd = chat_commands._extract_home_command(msg)
    assert cmd is not None and cmd[0] == "usage"


# ─── dispatch ───────────────────────────────────────────────────────


def test_home_summary_is_deterministic_and_skips_the_llm(rig):
    text = rig.say("!home")
    assert "Home Assistant: 3 entities, 1 unavailable" in text
    assert "Uptime Kuma: 1 of 2 up" in text
    assert rig.llm_calls == []


def test_home_streams_as_sse(rig):
    resp = rig.chat("!home", stream=True)
    assert resp.status_code == 200
    assert "chat.completion.chunk" in resp.text and "[DONE]" in resp.text


def test_home_search_sanitizes_attacker_names(rig):
    text = rig.say("!home evil")
    assert "\x00" not in text
    assert "1 match(es)" in text
    # Markdown specials and the link are neutralised, not rendered
    assert "\\*name\\*" in text and "\\[x]" in text


def test_net_includes_kuma_monitors_and_census(rig):
    text = rig.say("!net")
    assert "Devices: 1" in text
    assert "Kuma monitors:" in text
    assert "NAS: down" in text and "Router: up" in text


def test_net_shows_per_source_outage_lines(rig, monkeypatch):
    broken = Observation(
        now=NOW,
        configured=frozenset({"ha", "kuma", "census"}),
        kuma=OBS.kuma,
        census=OBS.census,
        errors={"ha": "HTTP 401"},
    )

    async def fake(cfg, now, **kw):
        return broken

    monkeypatch.setattr(sources, "observe", fake)
    assert "OUTAGE Home Assistant: HTTP 401" in rig.say("!net")


def test_unconfigured_profile_says_so_in_one_line(rig):
    rig.app.state.profile = Profile(name="t", raw={})
    for msg in ("!home", "!net", "!home kitchen"):
        assert rig.say(msg) == "Homelab watch is not configured."
    assert rig.fetches == []


def test_unset_env_block_is_not_configured(rig):
    rig.app.state.profile = Profile(
        name="t",
        raw={
            "homelab": {
                "home_assistant": {"url": "", "token": ""},
                "census": {"url": ""},
            }
        },
    )
    assert rig.say("!home") == "Homelab watch is not configured."
    assert rig.say("!home do light.turn_on light.kitchen") == (
        "Homelab watch is not configured."
    )
    assert rig.sink.sent == [] and rig.fetches == []


def test_do_sends_code_separately_and_reply_has_no_code(rig):
    reply = rig.say("!home do light.turn_on light.kitchen")
    assert len(rig.sink.sent) == 1
    code = rig.sink.sent[0].split("/home confirm ")[1].split("`")[0]
    assert len(code) == 6 and code.isdigit()
    assert code not in reply
    assert "separately" in reply
    assert rig.ha_calls == []


def test_do_then_confirm_runs_exactly_once(rig):
    rig.say("!home do light.turn_on light.kitchen")
    code = rig.sink.sent[0].split("/home confirm ")[1].split("`")[0]
    assert rig.say(f"!home confirm {code}").startswith("Done")
    assert rig.ha_calls == [("light", "turn_on", "light.kitchen")]
    assert rig.say(f"!home confirm {code}").startswith("That code was already used")
    assert len(rig.ha_calls) == 1


def test_do_not_in_allowlist_is_denied(rig):
    assert rig.say("!home do light.turn_on light.bedroom").startswith("Denied")
    assert rig.sink.sent == []


def test_do_hard_denied_domain_is_refused(rig):
    reply = rig.say("!home do lock.unlock lock.front_door")
    assert reply.startswith("Denied") and "never allowed" in reply
    assert rig.sink.sent == []


@pytest.mark.parametrize(
    "msg",
    [
        "please !home do light.turn_on light.kitchen",
        "!home do light.turn_on light.kitchen\nand also hello",
        "context line\n!home do light.turn_on light.kitchen",
    ],
)
def test_embedded_do_does_not_trigger(rig, msg):
    rig.chat(msg)  # falls through to the (disabled) LLM path; status is irrelevant
    assert rig.sink.sent == []
    assert rig.ha_calls == []


def test_embedded_confirm_does_not_redeem(rig):
    rig.say("!home do light.turn_on light.kitchen")
    code = rig.sink.sent[0].split("/home confirm ")[1].split("`")[0]
    rig.chat(f"look at this\n!home confirm {code}")
    rig.chat(f"!home confirm {code}\nthanks")
    assert rig.ha_calls == []
    assert rig.say(f"!home confirm {code}").startswith("Done")


def test_three_bad_codes_lock_confirmations(rig):
    rig.say("!home do light.turn_on light.kitchen")
    code = rig.sink.sent[0].split("/home confirm ")[1].split("`")[0]
    wrong = "000000" if code != "000000" else "111111"
    assert rig.say(f"!home confirm {wrong}") == "Invalid or expired code."
    assert rig.say(f"!home confirm {wrong}") == "Invalid or expired code."
    assert "disabled for 10 minutes" in rig.say(f"!home confirm {wrong}")
    assert any("disabled for 10 minutes" in m for m in rig.sink.sent[1:])
    assert "disabled" in rig.say(f"!home confirm {code}")
    assert rig.ha_calls == []


def test_usage_reply_for_malformed_whole_message(rig):
    assert rig.say("!home do") == chat_commands.HOME_DO_USAGE


def test_help_lists_the_commands(rig):
    text = rig.raw("!help")
    for needle in ("/home", "/net", "/home do", "/home confirm"):
        assert needle in text


def test_auth_still_required(rig):
    resp = rig.client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "!home"}]},
    )
    assert resp.status_code == 401
    assert not auth.bearer_ok(None, TOKEN)


# ─── reply marker and history ───────────────────────────────────────


@pytest.mark.parametrize(
    "msg",
    [
        "!home",
        "!net",
        "!home evil",
        "!home do",
        "!home do light.turn_on light.bedroom",
        "!home confirm 000000",
        "ctx\n!home do light.turn_on light.kitchen",
    ],
)
def test_every_reply_leads_with_the_marker(rig, msg):
    assert rig.raw(msg).split("\n", 1)[0] == HOMELAB_REPLY_MARKER


def test_unconfigured_reply_has_the_marker(rig):
    rig.app.state.profile = Profile(name="t", raw={})
    assert rig.raw("!home").split("\n", 1)[0] == HOMELAB_REPLY_MARKER


def test_homelab_turns_are_dropped_from_forwarded_history(rig, monkeypatch):
    import json
    from unittest.mock import AsyncMock

    import httpx

    body = {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}
    caller = AsyncMock(
        return_value=httpx.Response(200, content=json.dumps(body).encode())
    )
    monkeypatch.setattr(llm_proxy, "_call_provider", caller)
    monkeypatch.setattr(llm_proxy, "_background_notify", lambda *a, **k: None)
    # A tier must exist for the forwarded request to reach _call_provider;
    # never rely on keys in the developer's shell (CI has none).
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_BRIDGE_TOKEN", "test-key")
    leaked = rig.raw("!home evil")
    messages = [
        {"role": "user", "content": "!home evil"},
        {"role": "assistant", "content": leaked},
        {"role": "user", "content": "what did that say?"},
    ]
    resp = rig.client.post(
        "/v1/chat/completions", json={"messages": messages}, headers=AUTH
    )
    assert resp.status_code == 200
    sent = caller.call_args.args[2]["messages"]
    assert not any(m["role"] == "assistant" for m in sent)
    assert "Evil" not in json.dumps(sent)


def test_homelab_turns_in_list_content_are_dropped_too(rig, monkeypatch):
    """OpenClaw may replay an assistant turn as content parts, not a string."""
    import json
    from unittest.mock import AsyncMock

    import httpx

    body = {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}
    caller = AsyncMock(
        return_value=httpx.Response(200, content=json.dumps(body).encode())
    )
    monkeypatch.setattr(llm_proxy, "_call_provider", caller)
    monkeypatch.setattr(llm_proxy, "_background_notify", lambda *a, **k: None)
    # A tier must exist for the forwarded request to reach _call_provider;
    # never rely on keys in the developer's shell (CI has none).
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_BRIDGE_TOKEN", "test-key")
    leaked = rig.raw("!home evil")
    messages = [
        {"role": "user", "content": "!home evil"},
        {"role": "assistant", "content": [{"type": "text", "text": leaked}]},
        {"role": "user", "content": "what did that say?"},
    ]
    resp = rig.client.post(
        "/v1/chat/completions", json={"messages": messages}, headers=AUTH
    )
    assert resp.status_code == 200
    sent = caller.call_args.args[2]["messages"]
    assert not any(m["role"] == "assistant" for m in sent)
    assert "Evil" not in json.dumps(sent)


def test_confirm_code_is_masked_in_the_proxy_log(rig, capsys):
    rig.chat("!home confirm 424242")
    rig.chat("meta\n!home confirm 535353")
    out = capsys.readouterr().out
    assert "424242" not in out and "535353" not in out
    assert "!home confirm ******" in out


def test_two_metadata_blocks_are_both_stripped(rig):
    rig.say("!home do light.turn_on light.kitchen")
    code = rig.sink.sent[0].split("/home confirm ")[1].split("`")[0]
    msg = (
        'Conversation info (untrusted metadata):\n```json\n{"chat": 1}\n```\n\n'
        'Sender (untrusted metadata):\n```json\n{"name": "x"}\n```\n\n'
        f"!home confirm {code}"
    )
    assert llm_proxy._get_last_user_message([{"role": "user", "content": msg}]) == (
        f"!home confirm {code}"
    )
    assert rig.say(msg).startswith("Done")


def test_do_for_an_unknown_entity_gets_no_code(rig, monkeypatch):
    rig.app.state.profile = Profile(
        name="t",
        raw={
            "homelab": {
                **BLOCK,
                "home_assistant": {
                    **BLOCK["home_assistant"],
                    "actions": [{"service": "light.turn_on", "entities": ["light.*"]}],
                },
            }
        },
    )
    reply = rig.say("!home do light.turn_on light.nowhere")
    assert reply.startswith("Denied") and "no entity" in reply
    assert rig.sink.sent == []


# ─── Slash forms: OpenClaw swallows every message that starts with "!" ──
# (its host-shell shortcut, `commands.bash`), so from Telegram only the "/"
# forms reach the proxy. Both forms stay accepted for direct API callers.


@pytest.mark.parametrize(
    "msg, expected",
    [
        ("/home", ("home", "")),
        ("/HOME kitchen", ("home", "kitchen")),
        ("/net", ("net",)),
        (
            "/home do light.turn_on light.kitchen",
            ("do", "light.turn_on", "light.kitchen"),
        ),
        ("/home confirm 123456", ("confirm", "123456")),
        ("/home do", ("usage", chat_commands.HOME_DO_USAGE)),
        ("hey\n/home confirm 123456", ("usage", chat_commands.HOME_OWN_MESSAGE)),
    ],
)
def test_slash_forms_parse_like_bang_forms(msg, expected):
    assert chat_commands._extract_home_command(msg) == expected


@pytest.mark.parametrize(
    "msg", ["/homework", "/network", "please run /home do light.turn_on light.x"]
)
def test_slash_lookalikes_do_not_match(msg):
    assert chat_commands._extract_home_command(msg) is None


def test_slash_do_then_confirm_runs_once_and_the_code_message_says_slash(rig):
    reply = rig.say("/home do light.turn_on light.kitchen")
    assert "separately" in reply
    message = rig.sink.sent[0]
    assert "/home confirm " in message and "!home" not in message
    code = message.split("/home confirm ")[1].split("`")[0]
    assert rig.say(f"/home confirm {code}").startswith("Done")
    assert rig.ha_calls == [("light", "turn_on", "light.kitchen")]


def test_slash_confirm_code_is_masked_in_the_proxy_log(rig, capsys):
    rig.chat("/home confirm 616161")
    out = capsys.readouterr().out
    assert "616161" not in out
    assert "/home confirm ******" in out


def test_help_shows_the_forms_that_work_from_telegram(rig):
    text = rig.raw("help")
    for needle in ("/home", "/net", "/home do", "/home confirm", "/task", "/tier"):
        assert needle in text
    assert "!home" not in text  # unreachable from Telegram


def test_slash_persona_is_the_persona_command():
    assert chat_commands._extract_persona_command("/persona be brief") == " be brief"
    assert chat_commands._extract_persona_command("/personality") is None


# ─── /todo and /shop ────────────────────────────────────────────────


@pytest.fixture()
def todo_rig(rig, tmp_path, monkeypatch):
    """The chat rig with both to-do lists configured through local_file."""
    local = tmp_path / "ha-local.yaml"
    local.write_text("todo_lists: {todo: todo.todo, shop: todo.shopping_list}\n")
    block = {
        **BLOCK,
        "home_assistant": {**BLOCK["home_assistant"], "local_file": str(local)},
    }
    rig.app.state.profile = Profile(name="t", raw={"homelab": block})
    rig.added = []
    rig.lists = {"todo.todo": ["file taxes"], "todo.shopping_list": []}

    async def fake_add(cfg, entity_id, item, **kw):
        rig.added.append((entity_id, item))
        rig.lists[entity_id].append(item)

    async def fake_items(cfg, entity_id, **kw):
        return list(rig.lists[entity_id])

    monkeypatch.setattr(sources, "add_todo_item", fake_add)
    monkeypatch.setattr(sources, "fetch_todo_items", fake_items)
    return rig


def _todo_match(msg):
    """The registry's match in the tuple shape these tests were written for."""
    m = REGISTRY.match(msg)
    if m is None:
        return None
    if m.request is None:
        return ("usage", m.refusal)
    r = m.request
    return ("todo_add", r.word, r.item) if r.writes else ("todo_list", r.word)


@pytest.mark.parametrize(
    "msg, expected",
    [
        ("/todo buy milk", ("todo_add", "todo", "buy milk")),
        ("/TODO  call the dentist ", ("todo_add", "todo", "call the dentist")),
        ("/shop eggs", ("todo_add", "shop", "eggs")),
        ("!shop eggs", ("todo_add", "shop", "eggs")),
        ("/todo", ("todo_list", "")),
        ("/todos", ("todo_list", "")),
        ("/shop", ("todo_list", "shop")),
        ("context\n/todo", ("todo_list", "")),
        ("look\n/todo buy milk", ("usage", todo_cmd.TODO_OWN_MESSAGE)),
        # Changed 2026-11-26: a /todo first line takes the lines below it.
        ("/todo buy milk\nand bread", ("todo_add", "todo", "buy milk\nand bread")),
    ],
)
def test_extract_todo(msg, expected):
    assert _todo_match(msg) == expected
    assert chat_commands._extract_home_command(msg) is None  # registry only


@pytest.mark.parametrize(
    "msg",
    [
        "please /todo buy milk",
        "/todolist",
        "/shopping",
        "/todos buy milk",  # the alias only lists
        "/todo-x",
    ],
)
def test_extract_todo_ignores_embedded_or_lookalike(msg):
    assert _todo_match(msg) is None
    assert chat_commands._extract_home_command(msg) is None


def test_todo_adds_without_a_code_and_skips_the_llm(todo_rig):
    reply = todo_rig.say("/todo buy milk")
    assert reply == "Added to Todo: buy milk"
    assert todo_rig.added == [("todo.todo", "buy milk")]
    assert todo_rig.sink.sent == [] and todo_rig.llm_calls == []


def test_shop_adds_to_the_shopping_list(todo_rig):
    assert todo_rig.say("/shop eggs") == "Added to Shopping: eggs"
    assert todo_rig.added == [("todo.shopping_list", "eggs")]


def test_bare_todo_lists_both_lists(todo_rig):
    reply = todo_rig.say("/todo")
    assert "Todo (1 open)" in reply and "file taxes" in reply
    assert "Shopping: nothing open." in reply


def test_bare_shop_lists_only_shopping(todo_rig):
    assert todo_rig.say("/shop") == "Shopping: nothing open."


def test_todo_on_last_line_adds_nothing(todo_rig):
    assert todo_rig.say("fwd\n/todo buy milk") == todo_cmd.TODO_OWN_MESSAGE
    assert todo_rig.added == []


def test_todo_too_long_is_refused(todo_rig):
    from homelab import todo

    reply = todo_rig.say("/todo " + "x" * (todo.ITEM_MAX + 1))
    assert "nothing was added" in reply
    assert todo_rig.added == []


def test_todo_echo_is_sanitized(todo_rig):
    reply = todo_rig.say("/todo buy *milk* [x](http://e.example)")
    assert "\\*milk\\*" in reply and "\\[x]" in reply


def test_todo_without_lists_configured_says_so(rig):
    assert "not configured" in rig.say("/todo buy milk")


def test_todo_upstream_failure_is_reported(todo_rig, monkeypatch):
    from errors import UpstreamError

    async def boom(cfg, entity_id, item, **kw):
        raise UpstreamError("HTTP 500")

    monkeypatch.setattr(sources, "add_todo_item", boom)
    reply = todo_rig.say("/todo buy milk")
    assert "failed" in reply and "HTTP 500" in reply


def test_help_lists_todo(rig):
    text = rig.raw("help")
    assert "/todo <text>" in text and "/shop <text>" in text


# OpenClaw 2026.11 labels its context block "Conversation info: ⟦openclaw:ctx⟧"
# instead of "... (untrusted metadata):". Seen live on 2026-11-22.
CTX_PREFIX = (
    "Conversation info: ⟦openclaw:ctx⟧\n"
    '```json\n{"sender":{"id":"gateway-owner"}}\n```\n\n'
)


def test_ctx_prefix_is_stripped_from_the_last_user_message():
    msg = CTX_PREFIX + "/todo buy milk"
    assert llm_proxy._get_last_user_message([{"role": "user", "content": msg}]) == (
        "/todo buy milk"
    )


def test_todo_behind_the_ctx_prefix_adds(todo_rig):
    assert todo_rig.say(CTX_PREFIX + "/todo buy milk") == "Added to Todo: buy milk"
    assert todo_rig.added == [("todo.todo", "buy milk")]


def test_home_do_behind_the_ctx_prefix_issues_a_code(rig):
    assert "Confirmation code sent" in rig.say(
        CTX_PREFIX + "/home do light.turn_on light.kitchen"
    )


def test_ctx_marker_inside_the_message_is_not_stripped(todo_rig):
    msg = "please add\n" + CTX_PREFIX + "/todo buy milk"
    assert todo_rig.say(msg) == todo_cmd.TODO_OWN_MESSAGE
    assert todo_rig.added == []


# The registry dispatches where /todo used to be evaluated (just before
# /home), so a legacy command whose argument ends in a /todo line still wins.
@pytest.mark.parametrize(
    "msg",
    ["/task fix router\n/todo", "/task x\n/todo buy milk", "/sched list\n/todo"],
)
def test_legacy_command_with_a_trailing_todo_line_keeps_precedence(todo_rig, msg):
    full = todo_rig.raw(msg)
    assert not full.startswith(HOMELAB_REPLY_MARKER), full
    assert todo_rig.added == []


def test_todo_without_any_profile_says_not_configured(todo_rig):
    todo_rig.app.state.profile = None
    assert todo_rig.say("/todo buy milk") == "Homelab watch is not configured."
    assert todo_rig.added == []


def test_shop_adds_each_comma_separated_item(todo_rig):
    assert todo_rig.say("/shop milk, eggs") == "Added to Shopping: milk; eggs"
    assert todo_rig.added == [
        ("todo.shopping_list", "milk"),
        ("todo.shopping_list", "eggs"),
    ]


def test_todo_keeps_commas_inside_one_item(todo_rig):
    todo_rig.say("/todo call mum, ask about Sunday; file taxes")
    assert todo_rig.added == [
        ("todo.todo", "call mum, ask about Sunday"),
        ("todo.todo", "file taxes"),
    ]


def test_too_many_items_in_one_message_adds_nothing(todo_rig):
    from homelab import todo

    reply = todo_rig.say("/shop " + ", ".join(["x"] * (todo.ITEMS_MAX + 1)))
    assert "nothing was added" in reply
    assert todo_rig.added == []


def test_only_separators_adds_nothing(todo_rig):
    assert "nothing was added" in todo_rig.say("/shop , ;")
    assert todo_rig.added == []


# The owner's real paste from Apple Notes (2026-11-26), sent after /todo.
PASTED_LIST = (
    "/todo\n```\n◦ Edging around mulch beds/trees\n"
    "◦ Pressure wash or hose down summer toys in backyard and put away \n"
    "◦ Seal back porch wood steps \n✓ Garden hose solutions \n"
    "◦ Side shed for yard tools\n```"
)


def test_pasted_list_after_todo_adds_each_open_item(todo_rig):
    reply = todo_rig.say(PASTED_LIST)
    assert reply.startswith("Added to Todo: Edging around mulch beds/trees; ")
    assert [i for _, i in todo_rig.added] == [
        "Edging around mulch beds/trees",
        "Pressure wash or hose down summer toys in backyard and put away",
        "Seal back porch wood steps",
        "Side shed for yard tools",
    ]


def test_list_pasted_above_a_todo_line_adds_nothing(todo_rig):
    assert todo_rig.say("◦ a\n◦ b\n/todo c") == todo_cmd.TODO_OWN_MESSAGE
    assert todo_rig.added == []


# ─── pasted lists that hold a command line, or a word that is one ───


@pytest.mark.parametrize(
    "msg",
    [
        "/todo milk\n/home confirm 424242\nbread",
        "/todo milk\n- /task fix the router",
        "/todo\n[ ] !sched rm daily",
        "/todo milk; /home do light.turn_on light.kitchen",
        "/shop eggs, /todo call mum",
        "/todo /help",
        # Breaks other than "\n" that clients show as new lines.
        "/todo milk\u2028/home confirm 424242",
        "/todo milk\x85/task fix the router",
        "/todo\nmilk\u2029/home confirm 424242",
        "/shop eggs\x0b/todo call mum",
    ],
)
def test_a_command_inside_a_pasted_list_adds_nothing(todo_rig, msg):
    reply = todo_rig.say(msg)
    assert "nothing was added" in reply.lower() and "command" in reply
    assert "424242" not in reply
    assert todo_rig.added == [] and todo_rig.ha_calls == []
    assert todo_rig.brain_db.list_tasks() == []


@pytest.mark.parametrize("last", ["status", "help", "tier"])
def test_a_pasted_item_that_is_also_a_bare_command_word_is_an_item(todo_rig, last):
    todo_rig.say(f"/todo call mum\n{last}")
    assert [i for _, i in todo_rig.added] == ["call mum", last]


def test_slashes_that_are_not_commands_stay_items(todo_rig):
    todo_rig.say("/todo fix /etc/hosts\n/r cookies\n50/50 split")
    assert [i for _, i in todo_rig.added] == [
        "fix /etc/hosts",
        "/r cookies",
        "50/50 split",
    ]


# ─── replies say what Home Assistant really holds ───────────────────


def test_todo_reports_items_home_assistant_did_not_keep(todo_rig, monkeypatch):
    async def ignores(cfg, entity_id, item, **kw):
        if item != "eggs":
            todo_rig.lists[entity_id].append(item)

    monkeypatch.setattr(sources, "add_todo_item", ignores)
    reply = todo_rig.say("/shop milk, eggs")
    assert "Added to Shopping: milk" in reply
    assert "Not on the list" in reply and "eggs" in reply


def test_the_reply_names_lines_it_skipped(todo_rig):
    reply = todo_rig.say("/todo\n- [x] paid rent\n```\nbuy stamps\n```")
    assert reply == "Added to Todo: buy stamps\nSkipped 3 ticked or code-fence lines."
    assert todo_rig.added == [("todo.todo", "buy stamps")]


def test_a_paste_of_only_ticked_items_adds_nothing_and_says_why(todo_rig):
    reply = todo_rig.say("/todo\n- [x] paid rent")
    assert reply == "Nothing to add: every line was a ticked item or a code fence."
    assert todo_rig.added == []


def test_an_item_already_on_the_list_is_not_reported_as_added(todo_rig, monkeypatch):
    # HA keeps "file taxes" already; a quiet no-op must not read as an add.
    async def ignores(cfg, entity_id, item, **kw):
        return None

    monkeypatch.setattr(sources, "add_todo_item", ignores)
    reply = todo_rig.say("/todo file taxes")
    assert "Added to Todo" not in reply
    assert "Not on the list" in reply and "file taxes" in reply


def test_a_duplicate_add_that_lands_is_reported_as_added(todo_rig):
    reply = todo_rig.say("/todo file taxes")
    assert reply == "Added to Todo: file taxes"


def test_an_unreadable_list_before_the_add_still_confirms_after(todo_rig, monkeypatch):
    from errors import UpstreamError

    calls = []

    async def first_fails(cfg, entity_id, **kw):
        calls.append(entity_id)
        if len(calls) == 1:
            raise UpstreamError("HTTP 503")
        return list(todo_rig.lists[entity_id])

    monkeypatch.setattr(sources, "fetch_todo_items", first_fails)
    reply = todo_rig.say("/shop milk")
    assert reply == "Added to Shopping: milk"


def test_todo_says_when_it_cannot_confirm_the_add(todo_rig, monkeypatch):
    from errors import UpstreamError

    async def unreadable(cfg, entity_id, **kw):
        raise UpstreamError("HTTP 503")

    monkeypatch.setattr(sources, "fetch_todo_items", unreadable)
    reply = todo_rig.say("/todo buy milk")
    assert reply.startswith("Sent to Todo: buy milk")
    assert "not confirm" in reply and "HTTP 503" in reply


def test_partial_failure_names_what_was_added(todo_rig, monkeypatch):
    from errors import UpstreamError

    async def second_fails(cfg, entity_id, item, **kw):
        if item == "b":
            raise UpstreamError("HTTP 500")
        todo_rig.lists[entity_id].append(item)

    monkeypatch.setattr(sources, "add_todo_item", second_fails)
    reply = todo_rig.say("/todo a\nb\nc")
    assert "failed" in reply and "HTTP 500" in reply
    assert "Added: a." in reply and "Not added: b; c." in reply


def test_one_unreadable_list_does_not_hide_the_other(todo_rig, monkeypatch):
    from errors import UpstreamError

    async def shop_down(cfg, entity_id, **kw):
        if entity_id == "todo.shopping_list":
            raise UpstreamError("HTTP 502")
        return ["file taxes"]

    monkeypatch.setattr(sources, "fetch_todo_items", shop_down)
    reply = todo_rig.say("/todo")
    assert "file taxes" in reply
    assert "Shopping: could not read (HTTP 502)." in reply


def test_todo_turns_are_dropped_from_forwarded_history(todo_rig, monkeypatch):
    import json
    from unittest.mock import AsyncMock

    import httpx

    body = {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}
    caller = AsyncMock(
        return_value=httpx.Response(200, content=json.dumps(body).encode())
    )
    monkeypatch.setattr(llm_proxy, "_call_provider", caller)
    monkeypatch.setattr(llm_proxy, "_background_notify", lambda *a, **k: None)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    messages = [
        {"role": "user", "content": "/todo buy a surprise ring\nbread"},
        {"role": "assistant", "content": f"{HOMELAB_REPLY_MARKER}\nAdded"},
        {"role": "user", "content": "what's the weather?"},
    ]
    resp = todo_rig.client.post(
        "/v1/chat/completions", json={"messages": messages}, headers=AUTH
    )
    assert resp.status_code == 200
    sent = json.dumps(caller.call_args.args[2]["messages"])
    assert "surprise ring" not in sent and "weather" in sent


# ─── POST /commands/run: the connector's way in (TR-031) ───────────


def _run(rig, text, headers=AUTH):
    return rig.client.post("/commands/run", json={"text": text}, headers=headers)


def test_commands_run_answers_like_telegram_without_the_marker(rig):
    body = _run(rig, "/home").json()
    assert body["handled"] is True
    assert body["reply"] == rig.say("!home")
    assert not body["reply"].startswith(HOMELAB_REPLY_MARKER)
    assert rig.llm_calls == []


def test_commands_run_do_then_confirm_keeps_the_telegram_code(rig):
    reply = _run(rig, "/home do light.turn_on light.kitchen").json()["reply"]
    assert len(rig.sink.sent) == 1
    code = rig.sink.sent[0].split("/home confirm ")[1].split("`")[0]
    assert code not in reply
    assert rig.ha_calls == []
    done = _run(rig, f"/home confirm {code}").json()["reply"]
    assert done.startswith("Done")
    assert rig.ha_calls == [("light", "turn_on", "light.kitchen")]


def test_commands_run_keeps_the_whole_message_rule(rig):
    body = _run(rig, "note\n/home do light.turn_on light.kitchen").json()
    assert body["handled"] is True
    assert rig.sink.sent == [] and rig.ha_calls == []


def test_commands_run_never_calls_an_llm(rig):
    assert _run(rig, "what's the weather?").json() == {
        "handled": False,
        "reply": None,
    }
    assert rig.llm_calls == []


def test_commands_run_does_not_run_the_heartbeat(rig):
    assert _run(rig, "clawrange heartbeat: check").json()["handled"] is False


def test_commands_run_needs_the_token_and_text(rig):
    assert _run(rig, "/home", headers={}).status_code == 401
    bad = rig.client.post("/commands/run", json={"text": " "}, headers=AUTH)
    assert bad.status_code == 400
    long = rig.client.post("/commands/run", json={"text": "x" * 9000}, headers=AUTH)
    assert long.status_code == 400


def test_commands_run_masks_the_confirm_code_in_the_log(rig, capsys):
    _run(rig, "/home confirm 123456")
    out = capsys.readouterr().out
    assert "123456" not in out and "******" in out


# ─── snooze and quiet mode routes (TR-031) ─────────────────────────


def test_snooze_an_entity_then_list_and_end_it(rig):
    resp = rig.client.post(
        "/homelab/snooze",
        json={"target": "Sensor.Door", "minutes": 60},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["key"] == "ha:sensor.door"
    snoozed = rig.client.get("/homelab/mutes", headers=AUTH).json()["snoozed"]
    assert [s["key"] for s in snoozed] == ["ha:sensor.door"]
    rig.client.post(
        "/homelab/snooze", json={"target": "sensor.door", "minutes": 0}, headers=AUTH
    )
    assert rig.client.get("/homelab/mutes", headers=AUTH).json()["snoozed"] == []


def test_snooze_a_kuma_monitor_by_name(rig, monkeypatch):
    async def monitors(cfg, **kw):
        return OBS.kuma

    monkeypatch.setattr(sources, "fetch_kuma", monitors)
    resp = rig.client.post(
        "/homelab/snooze", json={"target": "nas", "minutes": 30}, headers=AUTH
    )
    assert resp.json()["key"] == "kuma:2"


@pytest.mark.parametrize(
    "body",
    [
        {"target": "no such monitor", "minutes": 30},
        {"target": "sensor.door", "minutes": -1},
        {"target": "sensor.door", "minutes": 7 * 24 * 60 + 1},
        {"target": "sensor.door", "minutes": "30"},
        {"target": "", "minutes": 30},
    ],
)
def test_bad_snooze_is_a_400(rig, monkeypatch, body):
    async def monitors(cfg, **kw):
        return OBS.kuma

    monkeypatch.setattr(sources, "fetch_kuma", monitors)
    resp = rig.client.post("/homelab/snooze", json=body, headers=AUTH)
    assert resp.status_code == 400


def test_quiet_mode_holds_watch_alerts(rig):
    resp = rig.client.post("/homelab/quiet", json={"minutes": 30}, headers=AUTH)
    assert resp.json()["quiet_until"]
    out = rig.client.post("/homelab/watch", headers=AUTH).json()
    assert out["delivered"] is None and rig.sink.sent == []
    assert out["suppressed"] == 0  # a first pass only learns baselines
    rig.client.post("/homelab/quiet", json={"minutes": 0}, headers=AUTH)
    assert rig.client.get("/homelab/mutes", headers=AUTH).json()["quiet_until"] is None
    too_long = rig.client.post("/homelab/quiet", json={"minutes": 241}, headers=AUTH)
    assert too_long.status_code == 400


def test_mute_routes_need_the_token(rig):
    assert rig.client.get("/homelab/mutes").status_code == 401
    assert rig.client.post("/homelab/quiet", json={"minutes": 5}).status_code == 401
