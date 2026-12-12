"""Offline tests for the ClawRange connector: auth gate and tool wiring."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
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


# ── Path escaping (review B1) ─────────────────────────────────────


def _sent_paths(monkeypatch, tool, args):
    """Call a tool and return the raw paths httpx actually sent."""
    sent = []

    def handler(request):
        sent.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient

    def client(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(server, "PROXY_AUTH_TOKEN", "t")
    monkeypatch.setattr(server.httpx, "AsyncClient", client)

    async def run():
        async with Client(server.create_server(None)) as c:
            return await c.call_tool(tool, args, raise_on_error=False)

    result = asyncio.run(run())
    return sent, result


def test_slug_keeps_slashes_and_escapes_the_rest(monkeypatch):
    sent, _ = _sent_paths(monkeypatch, "brain_get_page", {"slug": "clients/acme?x#y"})
    assert sent == ["/brain/pages/clients/acme%3Fx%23y"]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("brain_get_page", {"slug": "../../task/abc"}),
        ("brain_get_page", {"slug": "notes//x"}),
        ("brain_add_timeline", {"slug": "a/../../../homelab/x", "content": "c"}),
        ("task_get", {"task_id": "../sched"}),
        ("task_get", {"task_id": "abc/claim"}),
        ("research_sessions", {"session_id": ".."}),
    ],
)
def test_dot_segments_never_reach_workflows(monkeypatch, tool, args):
    sent, result = _sent_paths(monkeypatch, tool, args)
    assert sent == []
    assert result.is_error


def test_ids_are_escaped(monkeypatch):
    sent, _ = _sent_paths(monkeypatch, "task_get", {"task_id": "a b?c"})
    assert sent == ["/task/a%20b%3Fc"]


# ── Over HTTP with real auth (review I1, B2) ──────────────────────


@pytest.fixture
def http_client(monkeypatch, tmp_path):
    monkeypatch.setenv("FASTMCP_HOME", str(tmp_path))
    monkeypatch.delenv("CONNECTOR_DEV_NO_AUTH", raising=False)
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("CONNECTOR_PUBLIC_URL", "https://connector.example")
    monkeypatch.setenv("CONNECTOR_JWT_SIGNING_KEY", "k" * 40)
    monkeypatch.setenv("CONNECTOR_ALLOWED_GITHUB_LOGINS", "owner")
    from starlette.middleware import Middleware
    from starlette.testclient import TestClient

    app = server.create_server(server.build_auth()).http_app(
        path="/mcp",
        middleware=[Middleware(server.RegistrationGuard, limit=3)],
    )
    with TestClient(app, base_url="https://connector.example") as c:
        yield c


INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream"}


def test_mcp_without_token_is_401(http_client):
    r = http_client.post("/mcp", json=INIT, headers=MCP_HEADERS)
    assert r.status_code == 401
    assert "resource_metadata" in r.headers["www-authenticate"]


def test_mcp_with_forged_token_is_401(http_client):
    headers = {**MCP_HEADERS, "authorization": "Bearer not-a-real-token"}
    r = http_client.post("/mcp", json=INIT, headers=headers)
    assert r.status_code == 401


REG = {
    "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
    "client_name": "Claude",
    "token_endpoint_auth_method": "none",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
}


def test_registration_works_then_is_rate_limited(http_client):
    codes = [http_client.post("/register", json=REG).status_code for _ in range(4)]
    assert codes[:3] == [201, 201, 201]
    assert codes[3] == 429


def test_large_registration_is_refused(http_client):
    big = {**REG, "client_name": "x" * (server.REGISTRATION_MAX_BODY + 1)}
    assert http_client.post("/register", json=big).status_code == 413


def test_brain_list_pages_leaves_bodies_out(monkeypatch):
    page = {
        "slug": "notes/a",
        "title": "A",
        "page_type": "note",
        "compiled": "x" * 10_000,
        "updated_at": "2026-12-12",
    }

    async def fake_call(method, path, **kw):
        return {"pages": [page], "total": 1}

    monkeypatch.setattr(server, "_call", fake_call)

    async def run():
        async with Client(server.create_server(None)) as c:
            return (await c.call_tool("brain_list_pages", {})).data

    data = asyncio.run(run())
    assert data["pages"] == [
        {
            "slug": "notes/a",
            "title": "A",
            "page_type": "note",
            "updated_at": "2026-12-12",
        }
    ]
