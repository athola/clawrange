"""Offline tests for the ClawRange connector: auth gate and tool wiring."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from fastmcp import Client  # noqa: E402


def _ctx(login):
    token = None if login is None else SimpleNamespace(claims={"login": login})
    return SimpleNamespace(token=token, component=None)


def test_owner_only_allows_listed_login(monkeypatch):
    monkeypatch.setenv("CONNECTOR_ALLOWED_GITHUB_LOGINS", "athola")
    assert server.owner_only(_ctx("Athola"))
    assert not server.owner_only(_ctx("someone-else"))
    assert not server.owner_only(_ctx(None))


def test_empty_allowlist_fails_closed(monkeypatch):
    monkeypatch.setenv("CONNECTOR_ALLOWED_GITHUB_LOGINS", " , ")
    assert not server.owner_only(_ctx("athola"))


def test_build_auth_refuses_missing_settings(monkeypatch):
    for k in ("GITHUB_OAUTH_CLIENT_ID", "CONNECTOR_DEV_NO_AUTH"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SystemExit):
        server.build_auth()


def test_build_auth_refuses_empty_allowlist(monkeypatch, tmp_path):
    monkeypatch.setenv("FASTMCP_HOME", str(tmp_path))
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("CONNECTOR_PUBLIC_URL", "https://x.example")
    monkeypatch.setenv("CONNECTOR_JWT_SIGNING_KEY", "k" * 40)
    monkeypatch.setenv("CONNECTOR_ALLOWED_GITHUB_LOGINS", "")
    with pytest.raises(SystemExit):
        server.build_auth()


def test_tools_call_workflows_with_token(monkeypatch):
    calls = []

    async def fake_call(method, path, **kw):
        calls.append((method, path, kw))
        return {"ok": True}

    monkeypatch.setattr(server, "_call", fake_call)

    async def run():
        async with Client(server.create_server(None)) as c:
            names = {t.name for t in await c.list_tools()}
            assert "task_create" in names and "brain_search" in names
            assert not any("delete" in n or "confirm" in n for n in names)
            await c.call_tool("brain_search", {"q": "patio"})
            await c.call_tool("task_create", {"description": "check sealer"})

    asyncio.run(run())
    assert calls[0][:2] == ("GET", "/brain/search")
    assert calls[1][2]["json"]["source"] == "user"


def test_call_refuses_without_token(monkeypatch):
    monkeypatch.setattr(server, "PROXY_AUTH_TOKEN", "")
    with pytest.raises(Exception, match="PROXY_AUTH_TOKEN"):
        asyncio.run(server._call("GET", "/tier"))


def _task_list(monkeypatch, args, tasks):
    """Call task_list against a fake queue; return (API params, tool result)."""
    seen = []

    async def fake_call(method, path, **kw):
        seen.append(kw.get("params"))
        return {"tasks": tasks, "total": len(tasks)}

    monkeypatch.setattr(server, "_call", fake_call)

    async def run():
        async with Client(server.create_server(None)) as c:
            return (await c.call_tool("task_list", args)).structured_content

    out = asyncio.run(run())
    return seen[0], out


def _task(n, result=None):
    return {"id": str(n), "created_at": f"2026-12-{n:02d}", "result": result}


def test_task_list_defaults_to_pending(monkeypatch):
    params, _ = _task_list(monkeypatch, {}, [])
    assert params == {"status": "pending"}


def test_task_list_returns_newest_first_up_to_limit(monkeypatch):
    tasks = [_task(n) for n in (1, 3, 2)]
    _, out = _task_list(monkeypatch, {"status": "completed", "limit": 2}, tasks)
    assert [t["id"] for t in out["tasks"]] == ["3", "2"]
    assert (out["total"], out["returned"]) == (3, 2)


def test_task_list_shortens_long_results(monkeypatch):
    _, out = _task_list(monkeypatch, {}, [_task(1, "x" * 5000), _task(2, "short")])
    by_id = {t["id"]: t["result"] for t in out["tasks"]}
    assert by_id["2"] == "short"
    assert len(by_id["1"]) < 400 and "task_get" in by_id["1"]


def test_task_list_all_statuses_is_still_bounded(monkeypatch):
    params, out = _task_list(
        monkeypatch, {"status": "all"}, [_task(n) for n in range(1, 29)]
    )
    assert params == {"status": None}
    assert out["returned"] == 20
