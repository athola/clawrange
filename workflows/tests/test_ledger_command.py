"""/ledger chat command and its privacy rules (TR-022). Synthetic data."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import auth
import chat_commands
import llm
from app import create_app
from ledger import LEDGER_REPLY_MARKER, store
from tenant_profile import Profile

TOKEN = "ledger-chat-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BLOCK = {"books": ["business"], "currency": "USD", "max_amount": 5000}


@pytest.fixture()
def rig(brain_db, monkeypatch):
    monkeypatch.setattr(auth, "PROXY_AUTH_TOKEN", TOKEN)

    async def no_llm(*a, **k):
        raise AssertionError("/ledger must not call an LLM")

    monkeypatch.setattr(llm, "_call_provider", no_llm)
    monkeypatch.setattr(llm, "_llm_call", no_llm)
    app = create_app(brain_db=brain_db)
    app.state.profile = Profile(name="t", raw={"ledger": BLOCK})
    client = TestClient(app, raise_server_exceptions=False)

    class Rig:
        pass

    r = Rig()
    r.app, r.client, r.brain_db = app, client, brain_db

    def raw(text):
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": text}]},
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["choices"][0]["message"]["content"]

    def say(text):
        first, _, rest = raw(text).partition("\n")
        assert first == LEDGER_REPLY_MARKER
        return rest

    r.raw, r.say = raw, say
    return r


def test_add_income_records_and_echoes(rig):
    reply = rig.say(
        "/ledger add 450 income acme --cat consulting --date 2026-11-20 kickoff"
    )
    assert "#1" in reply and "+$450.00" in reply and "acme" in reply
    assert "2026-11-20" in reply
    row = store.get(rig.brain_db, 1)
    assert row["amount_minor"] == 45000
    assert row["category"] == "consulting"
    assert row["note"] == "kickoff"


def test_add_expense_is_negative_in_reply(rig):
    assert "-$12.50" in rig.say("/ledger add 12.50 expense hosting")


def test_bang_form_parses_too(rig):
    assert "+$5.00" in rig.say("!ledger add 5 income acme")


def test_hours_undo_list_month_verify(rig):
    rig.say("/ledger hours 6 acme")
    rig.say("/ledger add 100 income acme")
    assert "#3" in rig.say("/ledger undo 2")
    listing = rig.say("/ledger list")
    assert listing.index("#3") < listing.index("#1")
    month = rig.say("/ledger month")
    assert "net $0.00" in month and "hours 6" in month
    assert "ok" in rig.say("/ledger verify").lower()


def test_undo_takes_the_id_as_the_replies_show_it(rig):
    assert "Recorded #1" in rig.say("/ledger add 100 income acme")
    assert "(reverses #1)" in rig.say("/ledger undo #1")


def test_errors_are_plain_messages(rig):
    assert "cap" in rig.say("/ledger add 9999 income acme")
    assert "alias" in rig.say("/ledger add 5 income Acme")
    assert "future" in rig.say("/ledger add 5 income acme --date 2999-01-01")
    assert "no entry" in rig.say("/ledger undo 42")


def test_usage_for_bare_and_malformed(rig):
    assert "/ledger add" in rig.say("/ledger")
    assert "/ledger add" in rig.say("/ledger frobnicate")


def test_buried_command_executes_nothing(rig):
    reply = rig.say("hey can you\n/ledger add 450 income acme")
    assert "own message" in reply
    assert store.list_recent(rig.brain_db, limit=5) == []


def test_ledger_line_pasted_under_todo_is_never_a_todo_item(rig, monkeypatch):
    """/todo takes pasted lines as items; money must not reach Home Assistant."""
    from homelab import service

    added = []

    async def fake_add(*args, **kwargs):
        added.append((args, kwargs))
        return "added"

    for name in [n for n in dir(service) if n.startswith("add_todo")]:
        monkeypatch.setattr(service, name, fake_add)
    out = rig.say("/todo\n/ledger add 450 income secretclient")
    assert "nothing was recorded" in out
    assert added == []


# Every break str.splitlines() honours except "\n" and "\r\n": Telegram
# and other clients can render these as new lines, so the text after one is
# a pasted line, never part of the entry.
_OTHER_BREAKS = [
    "\r",
    "\x0b",
    "\x0c",
    "\x1c",
    "\x1d",
    "\x1e",
    "\x85",
    "\u2028",
    "\u2029",
]


@pytest.mark.parametrize("brk", _OTHER_BREAKS)
def test_a_ledger_line_over_a_paste_records_nothing(rig, brk):
    out = rig.say(f"/ledger add 450 income acme{brk}/todo milk{brk}eggs")
    assert "nothing was recorded" in out
    assert store.list_recent(rig.brain_db, limit=5) == []


@pytest.mark.parametrize("brk", _OTHER_BREAKS)
def test_a_ledger_line_under_todo_records_nothing(rig, brk):
    out = rig.say(f"/todo milk{brk}/ledger add 450 income acme")
    assert "nothing was recorded" in out
    assert store.list_recent(rig.brain_db, limit=5) == []


def test_metadata_envelope_is_accepted(rig):
    msg = (
        'Conversation info (untrusted metadata):\n```json\n{"chat": 1}\n```\n\n'
        "/ledger add 5 income acme"
    )
    assert "+$5.00" in rig.say(msg)


def test_openclaw_2026_11_6_context_marker_is_accepted(rig):
    # 2026.11.6 labels the block with a ctx marker and puts the timestamp
    # envelope in front of the label, not in front of the command.
    msg = (
        "[Sun 2026-11-29 15:04 CST] Conversation info: ⟦openclaw:ctx⟧\n"
        '```json\n{"sender":{"id":"1","name":"op"},"chat":{"id":"2"}}\n```\n\n'
        "/ledger add 5 income acme"
    )
    assert "+$5.00" in rig.say(msg)


def test_ctx_marker_does_not_unbury_a_command(rig):
    msg = (
        "Conversation info: ⟦openclaw:ctx⟧\n"
        '```json\n{"chat": 1}\n```\n\n'
        "hey can you\n/ledger add 450 income acme"
    )
    assert "own message" in rig.say(msg)
    assert store.list_recent(rig.brain_db, limit=5) == []


def test_not_configured_without_block(rig):
    rig.app.state.profile = Profile(name="t", raw={})
    assert "not configured" in rig.say("/ledger add 5 income acme")


def test_non_ledger_messages_are_not_intercepted():
    assert chat_commands._extract_ledger_command("ledger is a word") is None
    assert chat_commands._extract_ledger_command("/ledgerx add 5") is None


def test_ledger_turns_never_go_upstream(rig, monkeypatch):
    body = {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}
    caller = AsyncMock(
        return_value=httpx.Response(200, content=json.dumps(body).encode())
    )
    monkeypatch.setattr(llm, "_call_provider", caller)
    monkeypatch.setattr(llm, "_background_notify", lambda *a, **k: None)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    cmd = "/ledger add 450 income secretclient"
    reply = rig.raw(cmd)
    wrapped = 'Sender (untrusted metadata):\n```json\n{"name": "x"}\n```\n\n' + cmd
    messages = [
        {"role": "user", "content": wrapped},
        {"role": "assistant", "content": reply},
        {"role": "user", "content": [{"type": "text", "text": cmd}]},
        {"role": "assistant", "content": [{"type": "text", "text": reply}]},
        {"role": "user", "content": "what's the weather?"},
    ]
    resp = rig.client.post(
        "/v1/chat/completions", json={"messages": messages}, headers=AUTH
    )
    assert resp.status_code == 200
    sent = json.dumps(caller.call_args.args[2]["messages"])
    assert "secretclient" not in sent
    assert "450" not in sent
    assert "weather" in sent


def test_ledger_text_never_reaches_logs(rig, capsys, caplog):
    rig.say("/ledger add 450 income secretclient --cat tools a private note")
    out = capsys.readouterr()
    logged = out.out + out.err + caplog.text
    assert "secretclient" not in logged
    assert "450" not in logged
    assert "private note" not in logged


def test_default_date_uses_the_operator_timezone(monkeypatch):
    """21:00 in Chicago is already tomorrow in UTC; the entry must not be
    dated tomorrow, because entries cannot be edited."""
    from datetime import UTC, datetime

    monkeypatch.delenv("SCHEDULER_TZ", raising=False)
    profile = Profile(name="t", raw={"assistant": {"timezone": "America/Chicago"}})
    now = datetime(2026, 11, 30, 3, 0, tzinfo=UTC)
    assert chat_commands._ledger_today(profile, now=now).isoformat() == "2026-11-29"


def test_undo_is_dated_in_the_operator_timezone(rig, monkeypatch):
    from datetime import date

    rig.say("/ledger add 5 income acme --date 2026-11-01")
    monkeypatch.setattr(
        chat_commands, "_ledger_today", lambda *a, **k: date(2026, 11, 29)
    )
    assert "2026-11-29" in rig.say("/ledger undo 1")


def test_words_after_the_alias_are_the_note(rig):
    rig.say("/ledger add 450 income acme first invoice")
    row = store.get(rig.brain_db, 1)
    assert row["category"] is None
    assert row["note"] == "first invoice"


# ─── a /ledger line anywhere in a message (B3, #57) ─────────────────

LINE = "/ledger add 450 income secretclient"
BURIED = [
    f"{LINE}\nbread",
    f"hello\n{LINE}\nbread",
    f"/todo milk\n{LINE}\nbread",
    f"/todo milk\n- {LINE}\nbread",
    f"/todo\n[ ] {LINE}\nbread",
    f"/todo\n\u200b1. {LINE}\r\nbread",
    f"> {LINE}\nwhat is this?",
    f"/task look at this\n{LINE}",
    f"{LINE}\nhelp",
]


@pytest.fixture()
def no_homelab_writes(monkeypatch):
    from homelab import service

    added = []

    async def fake_add(*args, **kwargs):
        added.append(args)
        return "added"

    monkeypatch.setattr(service, "add_todo", fake_add)
    return added


@pytest.mark.parametrize("msg", BURIED)
def test_a_ledger_line_anywhere_is_refused_and_kept_private(
    rig, msg, no_homelab_writes, capsys, caplog
):
    assert "own message" in rig.say(msg)
    assert store.list_recent(rig.brain_db, limit=5) == []
    assert no_homelab_writes == []
    assert rig.brain_db.list_tasks() == []
    out = capsys.readouterr()
    logged = out.out + out.err + caplog.text
    assert "secretclient" not in logged and "450" not in logged


@pytest.mark.parametrize("msg", [*BURIED, f"/todo milk; {LINE}"])
def test_a_ledger_line_in_history_never_goes_upstream(rig, msg, monkeypatch):
    body = {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}
    caller = AsyncMock(
        return_value=httpx.Response(200, content=json.dumps(body).encode())
    )
    monkeypatch.setattr(llm, "_call_provider", caller)
    monkeypatch.setattr(llm, "_background_notify", lambda *a, **k: None)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    messages = [
        {"role": "user", "content": msg},
        {"role": "user", "content": "what's the weather?"},
    ]
    resp = rig.client.post(
        "/v1/chat/completions", json={"messages": messages}, headers=AUTH
    )
    assert resp.status_code == 200
    sent = json.dumps(caller.call_args.args[2]["messages"])
    assert "secretclient" not in sent and "weather" in sent


def test_an_inline_ledger_command_is_never_a_todo_item(rig, no_homelab_writes, capsys):
    assert "nothing was added" in rig.raw(f"/todo milk; {LINE}").lower()
    assert no_homelab_writes == []
    assert "secretclient" not in capsys.readouterr().out


def test_asking_about_the_ledger_still_reaches_the_model():
    assert chat_commands._extract_ledger_command("how does /ledger work?") is None
    assert chat_commands._extract_ledger_command("see /ledger\nthanks") is None


@pytest.mark.parametrize("gap", ["\u00a0", "\u202f", "\u200b ", "\u3000", ": "])
@pytest.mark.parametrize("head", ["", "/todo milk\n- "])
def test_odd_spaces_do_not_hide_a_ledger_line(rig, gap, head, no_homelab_writes):
    text = f"{head}/ledger{gap}add 450 income secretclient\nbread"
    assert "own message" in rig.say(text)
    assert no_homelab_writes == []


def test_an_invisible_character_inside_the_word_does_not_hide_it():
    assert chat_commands._extract_ledger_command("/led\u200bger add 450 income x")


# ─── The ledger stays off /commands/run (TR-022, TR-031) ───────────


@pytest.mark.parametrize(
    "text",
    [
        "/ledger list",
        "/ledger month",
        "/ledger add 450 income acme",
        "/ledger undo 1",
        "!LEDGER verify",
        "/todo milk\n/ledger add 450 income acme",
    ],
)
def test_commands_run_refuses_the_ledger(rig, text):
    rig.say("/ledger add 100 income acme")
    before = rig.brain_db.conn.execute("SELECT count(*) FROM ledger_entries").fetchone()
    resp = rig.client.post("/commands/run", json={"text": text}, headers=AUTH)
    assert resp.status_code == 403
    assert "Telegram only" in resp.json()["detail"]
    assert "acme" not in resp.text and "100" not in resp.text
    after = rig.brain_db.conn.execute("SELECT count(*) FROM ledger_entries").fetchone()
    assert after == before


def test_the_ledger_still_answers_from_telegram(rig):
    assert "acme" in rig.say("/ledger add 100 income acme")
