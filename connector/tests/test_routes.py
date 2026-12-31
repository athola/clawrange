"""Every connector tool must call a route that workflows really serves.

The other tests answer the calls themselves, so a route renamed in workflows
would leave them green and the tool broken.
"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from fastmcp import Client  # noqa: E402

# Each tool once, with arguments it accepts.
TOOLS: dict[str, dict] = {
    "alerts_recent": {},
    "brain_add_timeline": {"slug": "a/b", "content": "c"},
    "brain_get_page": {"slug": "a/b"},
    "brain_list_pages": {},
    "brain_save_page": {"slug": "a", "title": "t", "page_type": "note", "compiled": ""},
    "brain_search": {"q": "x"},
    "clawrange_command": {"text": "/sched list"},
    "command_help": {},
    "crm_query": {"prompt": "how many?"},
    "deals_search": {"query": "camping tent"},
    "hardening_plan": {},
    "home": {},
    "home_action_confirm": {"code": "123456"},
    "home_action_request": {"service": "light.turn_on", "entity_id": "light.x"},
    "homelab_mutes": {},
    "homelab_quiet": {"minutes": 1},
    "homelab_snooze": {"target": "x", "minutes": 1},
    "homelab_status": {},
    "monitoring_change_confirm": {"code": "123456"},
    "monitoring_change_propose": {"kind": "accept_ports"},
    "monitoring_settings": {},
    "network_status": {},
    "research_run": {"topic": "x"},
    "research_sessions": {"session_id": "ab12"},
    "schedule_pause": {"schedule": "a name"},
    "schedule_resume": {"schedule": "a name"},
    "schedule_run": {"schedule": "a name"},
    "security_status": {},
    "stack_status": {},
    "task_cancel": {"task_id": "ab12"},
    "task_create": {"description": "x"},
    "task_get": {"task_id": "ab12"},
    "task_list": {},
    "task_recent": {},
    "task_set_priority": {"task_id": "ab12", "priority": 1},
    "todo_add": {"items": "x"},
    "todo_show": {},
}
REPLY = {
    "alerts": [],
    "tasks": [],
    "total": 0,
    "pages": [],
    "schedules": [{"id": "ab12", "name": "a name"}],
    "handled": True,
    "reply": "ok",
}


@pytest.fixture
def routes(tmp_path):
    """Workflows' own routes, with a profile that turns every block on."""
    from app import create_app, init_profile, open_brain
    from tenant_profile import Profile

    brain = open_brain(str(tmp_path / "brain.db"))
    app = create_app(brain_db=brain)
    raw = {
        "crm": {"adapter": "sqlite", "sqlite": {"path": str(tmp_path / "crm.db")}},
        "homelab": {"home_assistant": {"url": "http://192.0.2.5", "token": "t"}},
    }
    init_profile(
        app,
        brain,
        profile=Profile(name="t", raw=raw),
        soul_path=str(tmp_path / "soul.md"),
    )
    yield app.router
    brain.conn.close()


def _served(router, method: str, path: str) -> bool:
    from starlette.routing import Match

    scope = {"type": "http", "method": method, "path": path, "headers": []}
    return any(r.matches(dict(scope))[0] is Match.FULL for r in router.routes)


def test_every_tool_calls_a_route_workflows_serves(monkeypatch, routes):
    calls: dict[str, set[tuple[str, str]]] = {}

    async def run():
        async with Client(server.create_server(None)) as c:
            # A new tool needs its line above.
            assert {t.name for t in await c.list_tools()} == set(TOOLS)
            for tool, args in TOOLS.items():
                seen = calls.setdefault(tool, set())

                async def fake_call(method, path, _seen=seen, **kw):
                    _seen.add((method, path))
                    return REPLY

                monkeypatch.setattr(server, "_call", fake_call)
                await c.call_tool(tool, args)
            await c.call_tool("research_sessions", {})

    asyncio.run(run())
    assert all(calls.values())
    wanted = set().union(*calls.values())
    wanted |= {("GET", path) for path in server.PROFILE_FEATURES.values()}
    assert ("POST", "/commands/run") in wanted
    missing = [call for call in sorted(wanted) if not _served(routes, *call)]
    assert missing == []
    assert not _served(routes, "GET", "/homelab/state")
