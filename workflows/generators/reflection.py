"""Persona reflection: ask the LLM for one adjustment, queue it as a proposal.

The prompt must never carry conversations, ledger or homelab text.
"""

from __future__ import annotations

import logging
import os

import llm
import persona_learning as pl
import tenant_profile
from generators import common

logger = logging.getLogger("clawrange.generators")


async def persona_reflect_generator(
    brain_db, profile_name=None, schedule_id: str | None = None, **kwargs
) -> str:
    """Ask the LLM for one persona adjustment and queue it as a proposal.

    Routes the reflection prompt through the LLM proxy and posts any
    suggestion as a [DRAFT] persona proposal under the active profile.
    The prompt carries no conversations: none are stored, and ledger and
    homelab turns must never reach an LLM. Only the reply's first non-empty
    line is used (models often add a justification line). Nothing is queued
    when no LLM tier answers or the suggestion fails validation. Returns the
    outcome and records it on ``schedule_id``'s row when one is given.
    """

    if not profile_name:
        active = tenant_profile.active_profile()
        # Same name active_profile() resolves, even when its file won't load.
        profile_name = (
            active.name if active else os.environ.get("CLAWRANGE_PROFILE") or "starter"
        )
    prompt = (
        "Suggest at most ONE concrete persona adjustment (tone/format/priority) "
        "for a personal assistant that answers its operator on Telegram. You "
        "have not been given any conversation, so do not claim to have seen "
        "one. Reply with a single imperative sentence, or 'none'."
    )
    reply = await llm._llm_call(prompt, max_tokens=80)
    status = _queue_reflection(brain_db, profile_name, reply)
    common._record_status(brain_db, schedule_id, status)
    logger.info("persona_reflect: %s", status)
    return status


def _queue_reflection(brain_db, profile_name: str, reply: str | None) -> str:
    """Propose the reply's suggestion, if any; returns the schedule status."""
    if not reply:
        return "error: no LLM tier answered"
    lines = [ln.strip() for ln in reply.splitlines() if ln.strip()]
    suggestion = lines[0] if lines else ""
    if not suggestion or suggestion.lower().startswith("none"):
        return "ok (nothing suggested)"
    try:
        row = pl.propose(
            brain_db, profile_name, "persona", "Reflection", suggestion, "reflect"
        )
    except ValueError as exc:
        logger.warning("persona_reflect: suggestion skipped: %s", exc)
        return f"ok (suggestion rejected: {exc})"
    if row.get("duplicate"):
        return f"ok (suggested again what is already {row['status']})"
    return "ok (1 proposal queued)"
