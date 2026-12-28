"""Connector fixes from the PR #69 review: dev bind, page saves, GitHub ids."""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from fastmcp import Client  # noqa: E402


def _served_host(monkeypatch, auth) -> str:
    """The address main() binds, with ``auth`` as what build_auth returns."""
    ran = {}
    # Its handler would outlive this test and hold on to a captured stderr.
    monkeypatch.setattr(server, "_log_to_stderr", lambda: None)
    monkeypatch.setattr(server, "probe_features", lambda: set())
    monkeypatch.setattr(server, "build_auth", lambda: auth)
    fake = SimpleNamespace(run=lambda **kw: ran.update(kw))
    monkeypatch.setattr(server, "create_server", lambda *a, **kw: fake)
    server.main()
    return ran["host"]


def test_with_auth_the_container_still_binds_every_interface(monkeypatch):
    """Compose publishes 127.0.0.1:8765 to the container's own address, so a
    loopback bind inside it would cut off the connector."""
    monkeypatch.delenv("CONNECTOR_HOST", raising=False)
    assert _served_host(monkeypatch, object()) == "0.0.0.0"
    monkeypatch.setenv("CONNECTOR_HOST", "10.0.0.5")
    assert _served_host(monkeypatch, object()) == "10.0.0.5"


def test_without_auth_it_binds_loopback_only(monkeypatch):
    monkeypatch.delenv("CONNECTOR_HOST", raising=False)
    assert _served_host(monkeypatch, None) == "127.0.0.1"
    monkeypatch.setenv("CONNECTOR_HOST", "0.0.0.0")
    with pytest.raises(SystemExit, match="CONNECTOR_DEV_NO_AUTH"):
        _served_host(monkeypatch, None)


def _save(monkeypatch, args):
    calls = []

    async def fake_call(method, path, **kw):
        calls.append(kw["json"])
        return {"ok": True}

    monkeypatch.setattr(server, "_call", fake_call)

    async def run():
        async with Client(server.create_server(None)) as c:
            return await c.call_tool("brain_save_page", args, raise_on_error=False)

    return calls, asyncio.run(run())


PAGE = {"slug": "notes/a", "title": "A", "page_type": "note"}


def test_saving_a_page_without_its_body_is_refused(monkeypatch):
    """The body used to default to "", which blanked an existing page."""
    calls, result = _save(monkeypatch, PAGE)
    assert result.is_error and calls == []
    calls, result = _save(monkeypatch, {**PAGE, "compiled": "text"})
    assert not result.is_error and calls == [{**PAGE, "compiled": "text"}]


@pytest.mark.parametrize("slug", ["a//b", "/a", "a/", "a/../b", ""])
def test_a_slug_that_could_not_be_reopened_is_not_saved(monkeypatch, slug):
    calls, result = _save(monkeypatch, {**PAGE, "slug": slug, "compiled": "x"})
    assert result.is_error and calls == []


def _allowed(claims) -> bool:
    ctx = SimpleNamespace(token=SimpleNamespace(claims=claims), component=None)
    return server.owner_only(ctx)


OWNER = {"login": "Athola", "sub": "123"}


@pytest.mark.parametrize("ids", [None, "", " , "])
def test_without_github_ids_the_login_alone_decides(monkeypatch, ids):
    monkeypatch.setenv("CONNECTOR_ALLOWED_GITHUB_LOGINS", "athola")
    if ids is None:
        monkeypatch.delenv("CONNECTOR_ALLOWED_GITHUB_IDS", raising=False)
    else:
        monkeypatch.setenv("CONNECTOR_ALLOWED_GITHUB_IDS", ids)
    assert _allowed(OWNER) and _allowed({"login": "athola"})
    assert not _allowed({"login": "someone", "sub": "123"})


def test_github_ids_also_pin_the_account(monkeypatch):
    """A login can be renamed and taken by somebody else; the id cannot."""
    monkeypatch.setenv("CONNECTOR_ALLOWED_GITHUB_LOGINS", "athola")
    monkeypatch.setenv("CONNECTOR_ALLOWED_GITHUB_IDS", "123, 456")
    assert _allowed(OWNER)
    assert not _allowed({"login": "athola", "sub": "999"})
    assert not _allowed({"login": "athola"})
    assert not _allowed({"login": "someone", "sub": "123"})
