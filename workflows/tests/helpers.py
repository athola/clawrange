"""Small helpers shared by several test modules."""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx

import heartbeat
import llm_proxy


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
    asyncio.run(heartbeat._handle_heartbeat(False, brain_db=brain_db))


def pending_descs(*, brain_db) -> list[str]:
    return [t["description"] for t in brain_db.list_tasks(status="pending")]
