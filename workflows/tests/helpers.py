"""Small helpers shared by several test modules."""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx

import heartbeat
import llm_proxy


def ticking(read: Callable[[], datetime]) -> Callable[[], datetime]:
    """``read``, but each reading is later than the one before.

    Real clocks repeat a microsecond and step backwards (WSL does), which
    made tests that compare two writes fail at random."""
    last: datetime | None = None

    def now() -> datetime:
        nonlocal last
        value = read()
        if last is not None and value <= last:
            value = last + timedelta(microseconds=1)
        last = value
        return value

    return now


def patch_balance(value):
    """Patch the OpenRouter balance lookup to return ``value``."""
    return patch.object(
        llm_proxy, "_check_openrouter_balance", AsyncMock(return_value=value)
    )


def ok_reply(text: str = "Here is a proper answer to the question.") -> httpx.Response:
    """A provider's 200 chat completion carrying ``text``."""
    return httpx.Response(
        200, json={"choices": [{"message": {"role": "assistant", "content": text}}]}
    )


def beat(*, brain_db) -> None:
    """Run one heartbeat cycle."""
    asyncio.run(heartbeat._handle_heartbeat(brain_db=brain_db))


def pending_descs(*, brain_db) -> list[str]:
    return [t["description"] for t in brain_db.list_tasks(status="pending")]
