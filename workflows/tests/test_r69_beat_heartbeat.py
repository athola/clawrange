"""Heartbeat task handling: findings left open by the PR #69 review."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

import digest
import heartbeat
import llm_proxy
import research
from tests.helpers import beat


@pytest.fixture()
def quiet(monkeypatch, tmp_path):
    """A heartbeat with a known balance and no digest due."""
    monkeypatch.setattr(
        llm_proxy, "_check_openrouter_balance", AsyncMock(return_value=50.0)
    )
    monkeypatch.setattr("telegram.notify", AsyncMock(return_value=True))
    monkeypatch.setattr(heartbeat, "_llm_retry_counts", {})
    monkeypatch.setenv("HEARTBEAT_DIGEST_STATE", str(tmp_path / "digest.json"))
    monkeypatch.setenv("HEARTBEAT_SEEN_PATH", str(tmp_path / "seen.json"))
    monkeypatch.setattr(
        digest, "_digest_state", {"lines": [], "last_flush": time.time()}
    )


# ─── the task POST /scan/reddit queues ────────────────────────────


@pytest.mark.usefixtures("quiet")
def test_scan_report_task_starts_no_search(monkeypatch, brain_db):
    """The scan already ran: closing its task must not pay for another one."""
    orchestrate = AsyncMock(return_value={"findings": []})
    llm = AsyncMock(return_value="made up")
    monkeypatch.setattr(research, "orchestrate_research", orchestrate)
    monkeypatch.setattr(llm_proxy, "_llm_call", llm)
    task = brain_db.create_task(
        "Reddit scan: 'mcp' found 3 posts across ['ClaudeAI']", 3, "scan"
    )

    beat(brain_db=brain_db)

    orchestrate.assert_not_awaited()
    llm.assert_not_awaited()
    done = brain_db.get_task(task["id"])
    assert done["status"] == "completed"
    assert "found 3 posts" in digest._digest_state["lines"][0]


# ─── a heartbeat cancelled mid-work ───────────────────────────────


@pytest.mark.usefixtures("quiet")
@pytest.mark.parametrize("cancelled_too", [False, True])
def test_cancelled_heartbeat_releases_its_task(monkeypatch, brain_db, cancelled_too):
    task = brain_db.create_task("Write the notes", 3, "user")

    async def run() -> None:
        working = asyncio.Event()

        async def work(*_args):
            working.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(heartbeat, "_run_heartbeat_task", work)
        cycle = asyncio.create_task(heartbeat._handle_heartbeat(brain_db=brain_db))
        await working.wait()
        assert brain_db.get_task(task["id"])["status"] == "active"
        if cancelled_too:  # the operator cancelled the task meanwhile
            brain_db.cancel_task(task["id"])
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle

    asyncio.run(run())
    after = brain_db.get_task(task["id"])
    if cancelled_too:
        assert after["status"] == "cancelled"
    else:
        assert after["status"] == "pending"
        assert after["claimed_at"] is None
    assert digest._digest_state["lines"] == []
