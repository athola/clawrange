"""Offline tests for the connector's home network security tools."""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from fastmcp import Client  # noqa: E402
from fastmcp.exceptions import ToolError  # noqa: E402

TOOLS = {
    "security_status",
    "hardening_plan",
    "monitoring_settings",
    "monitoring_change_propose",
    "monitoring_change_confirm",
}


def _run(monkeypatch, tool, args, reply=None, features=None):
    calls = []

    async def fake_call(method, path, **kw):
        calls.append((method, path, kw))
        return reply if reply is not None else {"ok": True}

    monkeypatch.setattr(server, "_call", fake_call)

    async def go():
        async with Client(server.create_server(None, features=features)) as c:
            return (await c.call_tool(tool, args)).structured_content

    return calls, asyncio.run(go())


def test_tools_are_offered_only_with_homelab():
    async def names(features):
        async with Client(server.create_server(None, features=features)) as c:
            return {t.name for t in await c.list_tools()}

    assert TOOLS <= asyncio.run(names({"homelab"}))
    assert not TOOLS & asyncio.run(names(set()))


def test_read_tools_are_marked_read_only():
    async def tools():
        async with Client(server.create_server(None)) as c:
            return {t.name: t for t in await c.list_tools()}

    found = asyncio.run(tools())
    for name in ("security_status", "hardening_plan", "monitoring_settings"):
        assert found[name].annotations.read_only_hint is True
    # Both steps can silence monitoring for good (TR-031's rule).
    for name in ("monitoring_change_propose", "monitoring_change_confirm"):
        assert found[name].annotations.read_only_hint is False
        assert found[name].annotations.destructive_hint is True


def test_security_alerts_go_through_alerts_recent():
    async def tools():
        async with Client(server.create_server(None)) as c:
            return {t.name: t for t in await c.list_tools()}

    found = asyncio.run(tools())
    assert "security_alerts" not in found
    text = " ".join(found["alerts_recent"].description.split())
    assert "monitors down) pass source=homelab_watch;" in text
    assert "cancelled by wrong codes pass source=homelab." in text
    assert "source=catch-up" in text and "caught_up_at" in text


def test_security_status_names_every_verdict():
    async def tools():
        async with Client(server.create_server(None)) as c:
            return {t.name: t for t in await c.list_tools()}

    text = " ".join(asyncio.run(tools())["security_status"].description.split())
    assert "(ok, attention, partial, unknown)" in text
    assert "was never published" in text
    assert "too old gives `attention`" in text


def test_security_status_passes_the_window(monkeypatch):
    calls, _ = _run(monkeypatch, "security_status", {"new_device_days": 3})
    assert calls == [("GET", "/homelab/security", {"params": {"new_days": 3}})]


def test_propose_is_a_dry_run_by_default(monkeypatch):
    calls, _ = _run(
        monkeypatch,
        "monitoring_change_propose",
        {"kind": "threshold", "name": "flood_threshold", "value": "25"},
    )
    method, path, kw = calls[0]
    assert (method, path) == ("POST", "/homelab/settings/propose")
    assert kw["json"] == {
        "kind": "threshold",
        "name": "flood_threshold",
        "value": 25,
        "dry_run": True,
    }


def test_propose_passes_dry_run_false_only_when_asked(monkeypatch):
    calls, _ = _run(
        monkeypatch,
        "monitoring_change_propose",
        {
            "kind": "kev_reviewed",
            "op": "add",
            "value": "CVE-2023-30799",
            "dry_run": False,
        },
    )
    assert calls[0][2]["json"]["dry_run"] is False


@pytest.mark.parametrize("code", ["12345", "1234567", "abc123", "12 34 56"])
def test_confirm_refuses_a_malformed_code_before_calling(monkeypatch, code):
    with pytest.raises(ToolError):
        _run(monkeypatch, "monitoring_change_confirm", {"code": code})


def test_confirm_sends_the_code(monkeypatch):
    calls, _ = _run(monkeypatch, "monitoring_change_confirm", {"code": " 042117 "})
    assert calls == [
        ("POST", "/homelab/settings/confirm", {"json": {"code": "042117"}})
    ]


@pytest.mark.parametrize("value", ["abc", "\u00b2", "-1"])
def test_threshold_text_that_is_not_a_number_never_calls(monkeypatch, value):
    with pytest.raises(ToolError, match="whole number"):
        _run(
            monkeypatch,
            "monitoring_change_propose",
            {"kind": "threshold", "name": "flood_threshold", "value": value},
        )
