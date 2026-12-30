"""Offline tests for the control tools (TR-031): each sends one command."""

import asyncio
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import controls  # noqa: E402
import server  # noqa: E402
from fastmcp import Client  # noqa: E402
from fastmcp.exceptions import ToolError  # noqa: E402


@pytest.fixture()
def sent(monkeypatch):
    """Every workflows call the tools make, answered as handled."""
    calls = []

    async def fake_call(method, path, **kw):
        calls.append((method, path, kw.get("json")))
        if path == "/commands/run":
            text = kw["json"]["text"]
            if text.startswith("/home do"):
                return {"handled": True, "reply": "Confirmation code sent to x"}
            return {"handled": True, "reply": f"ran {text}"}
        return {"ok": True}

    monkeypatch.setattr(server, "_call", fake_call)
    return calls


def run(tool, args=None, features=None):
    async def go():
        async with Client(server.create_server(None, features=features)) as c:
            return await c.call_tool(tool, args or {})

    return asyncio.run(go())


def texts(calls):
    return [c[2]["text"] for c in calls if c[1] == "/commands/run"]


@pytest.mark.parametrize(
    ("tool", "args", "command"),
    [
        ("command_help", {}, "help"),
        ("task_recent", {}, "/task tail"),
        ("task_cancel", {"task_id": "ab12cd34"}, "/task cancel ab12cd34"),
        (
            "task_set_priority",
            {"task_id": "ab12cd34", "priority": 1},
            "/task priority ab12cd34 1",
        ),
        ("schedule_run", {"schedule": "homelab_report"}, "/sched run homelab_report"),
        ("schedule_pause", {"schedule": "hot_pulse"}, "/sched pause hot_pulse"),
        ("schedule_resume", {"schedule": "hot_pulse"}, "/sched resume hot_pulse"),
        ("home", {}, "/home"),
        ("home", {"search": "kitchen"}, "/home kitchen"),
        ("network_status", {}, "/net"),
        (
            "home_action_request",
            {"service": "Light.Turn_Off", "entity_id": "light.kitchen"},
            "/home do light.turn_off light.kitchen",
        ),
        ("home_action_confirm", {"code": "123456"}, "/home confirm 123456"),
        ("todo_show", {}, "/todo"),
        ("todo_show", {"which": "shopping"}, "/shop"),
        ("todo_add", {"items": "milk; eggs", "which": "shopping"}, "/shop milk; eggs"),
        ("clawrange_command", {"text": " /sched list "}, "/sched list"),
    ],
)
def test_each_tool_sends_its_one_command(sent, tool, args, command):
    run(tool, args)
    assert texts(sent) == [command]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("task_cancel", {"task_id": "x y"}),
        ("task_cancel", {"task_id": "x\n/home confirm 123456"}),
        ("schedule_run", {"schedule": "a\n/home confirm 123456"}),
        ("schedule_run", {"schedule": "/task cancel ab12cd34"}),
        ("home", {"search": "kitchen\n/home do light.turn_on light.x"}),
        ("home", {"search": "do light.turn_on light.x"}),
        ("home", {"search": "/net"}),
        ("home_action_request", {"service": "light", "entity_id": "light.x"}),
        ("home_action_request", {"service": "light.on x", "entity_id": "light.x"}),
        ("home_action_confirm", {"code": "12345"}),
        ("home_action_confirm", {"code": "１２３４５６"}),
        ("todo_add", {"items": "milk\neggs"}),
        ("todo_add", {"items": "/task do something"}),
        ("clawrange_command", {"text": "please cancel everything"}),
        ("clawrange_command", {"text": "   "}),
        ("clawrange_command", {"text": "/sched list\n/task cancel ab12cd34"}),
        ("clawrange_command", {"text": "/sched list\r/task cancel ab12cd34"}),
        ("clawrange_command", {"text": "/sched list\u2028/task cancel x"}),
        ("todo_add", {"items": "milk\reggs"}),
        ("todo_add", {"items": "milk\u2028eggs"}),
        ("todo_add", {"items": "x" * 501}),
        ("home", {"search": "confirm 123456"}),
        ("home", {"search": "CONFIRM 123456"}),
        ("homelab_snooze", {"target": "router", "minutes": 7 * 24 * 60 + 1}),
        ("homelab_quiet", {"minutes": 241}),
        ("clawrange_command", {"text": "/ledger list"}),
        ("clawrange_command", {"text": "/ledger add 5 income acme"}),
        ("clawrange_command", {"text": "!LEDGER month"}),
        ("clawrange_command", {"text": "  /Ledger verify"}),
    ],
)
def test_bad_arguments_send_nothing(sent, tool, args):
    with pytest.raises(ToolError):
        run(tool, args)
    assert sent == []


NAMED = {
    "schedules": [
        {"id": "ab12cd34", "name": "Homelab watch (Home Assistant, Uptime Kuma)"},
        {"id": "ef56ab78", "name": "Zoë's digest; daily"},
        {"id": "x y", "name": "Odd id"},
    ]
}


@pytest.fixture()
def with_names(monkeypatch, sent):
    fake = server._call

    async def call(method, path, **kw):
        reply = await fake(method, path, **kw)
        return NAMED if path == "/sched" else reply

    monkeypatch.setattr(server, "_call", call)
    return sent


@pytest.mark.parametrize("verb", ["run", "pause", "resume"])
@pytest.mark.parametrize("row", NAMED["schedules"][:2], ids=lambda r: r["id"])
def test_a_schedule_name_is_sent_as_its_id(with_names, verb, row):
    """stack_status shows names like these; only the id enters the command."""
    run(f"schedule_{verb}", {"schedule": f" {row['name']} "})
    assert texts(with_names) == [f"/sched {verb} {row['id']}"]


@pytest.mark.parametrize("name", ["a;b", "homelab watch (home", "Odd id"])
def test_a_name_no_schedule_has_sends_no_command(with_names, name):
    with pytest.raises(ToolError):
        run("schedule_run", {"schedule": name})
    assert with_names == [("GET", "/sched", None)]


def test_action_request_tells_claude_the_code_is_in_telegram(sent):
    result = run(
        "home_action_request", {"service": "light.turn_on", "entity_id": "light.k"}
    )
    text = result.content[0].text
    assert controls.CONFIRM_HELP in text
    assert not re.search(r"[0-9]{6}", text)


def test_unhandled_text_is_an_error(monkeypatch):
    async def fake_call(method, path, **kw):
        return {"handled": False, "reply": None}

    monkeypatch.setattr(server, "_call", fake_call)
    with pytest.raises(ToolError, match="did not take that as a command"):
        run("clawrange_command", {"text": "/nosuch"})


def test_snooze_and_quiet_use_their_routes(sent):
    run("homelab_snooze", {"target": "media_player.lg_tv", "minutes": 120})
    run("homelab_quiet", {"minutes": 30})
    run("homelab_mutes")
    assert sent == [
        ("POST", "/homelab/snooze", {"target": "media_player.lg_tv", "minutes": 120}),
        ("POST", "/homelab/quiet", {"minutes": 30}),
        ("GET", "/homelab/mutes", None),
    ]


def test_homelab_tools_need_the_homelab_feature(sent):
    async def names(features):
        async with Client(server.create_server(None, features=features)) as c:
            return {t.name for t in await c.list_tools()}

    without = asyncio.run(names(set()))
    with_homelab = asyncio.run(names({"homelab"}))
    homelab_only = {
        "home",
        "network_status",
        "home_action_request",
        "home_action_confirm",
        "todo_show",
        "todo_add",
        "homelab_snooze",
        "homelab_quiet",
        "homelab_mutes",
    }
    assert not homelab_only & without
    assert homelab_only <= with_homelab
    assert {"schedule_run", "task_cancel", "clawrange_command"} <= without


def test_destructive_tools_are_marked(sent):
    async def annotations():
        async with Client(server.create_server(None)) as c:
            return {t.name: t.annotations for t in await c.list_tools()}

    ann = asyncio.run(annotations())
    destructive = (
        "task_cancel",
        "home_action_confirm",
        "clawrange_command",
        "schedule_pause",
        "homelab_snooze",
        "homelab_quiet",
    )
    for name in destructive:
        assert ann[name].destructiveHint is True, name
    for name in ("home", "network_status", "command_help", "homelab_mutes"):
        assert ann[name].readOnlyHint is True, name
    for name in ("home_action_request", "schedule_run"):
        assert ann[name].readOnlyHint is False and ann[name].openWorldHint, name
    for name in ("task_set_priority", "todo_add", "schedule_resume"):
        assert ann[name].readOnlyHint is False, name
        assert ann[name].destructiveHint is False, name


def test_telegram_escapes_are_removed_from_replies(monkeypatch):
    async def fake_call(method, path, **kw):
        return {"handled": True, "reply": "Done: light.turn\\_on on light.kitchen\\."}

    monkeypatch.setattr(server, "_call", fake_call)
    result = run("home_action_confirm", {"code": "123456"})
    assert result.content[0].text == "Done: light.turn_on on light.kitchen."


def test_ledger_refusal_says_why(sent):
    """The ledger stays out of Claude's context (TR-022)."""
    with pytest.raises(ToolError, match="Telegram only"):
        run("clawrange_command", {"text": "/ledger month"})
    assert sent == []
