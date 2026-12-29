"""Approving and rejecting a learning: its task, its render, their order."""

from __future__ import annotations

import threading

import pytest

import persona
import persona_learning as pl


def _propose(db, content: str = "be brief") -> dict:
    return pl.propose(db, "s", "persona", "Tone", content, "feedback")


def _contents(rows) -> list[str]:
    return [r["content"] for r in rows]


@pytest.mark.parametrize(
    ("decide", "word"), [(pl.approve, "approved"), (pl.reject, "rejected")]
)
def test_a_decision_closes_the_draft_task(brain_db, decide, word):
    """The task stayed pending, so the stale-queue report counted a draft
    that nobody could ever finish."""
    row = _propose(brain_db)
    decide(brain_db, "s", row["id"], lambda rows: {})
    task = brain_db.get_task(row["task_id"])
    assert task["status"] == "completed"
    assert word in task["result"]
    # Repeating the decision is how a failed render is retried.
    decide(brain_db, "s", row["id"], lambda rows: {})


def test_a_cancelled_task_does_not_block_the_decision(brain_db):
    row = _propose(brain_db)
    brain_db.cancel_task(row["task_id"])
    out = pl.approve(brain_db, "s", row["id"], lambda rows: {"soul": True})
    assert out["status"] == "approved" and out["render"] == {"soul": True}


def test_a_slow_render_cannot_undo_a_later_rejection(brain_db):
    """The approve's older set was written after the reject's newer one."""
    row = _propose(brain_db)
    rendering, go_on, disk = threading.Event(), threading.Event(), {}

    def slow(rows):
        rendering.set()
        go_on.wait(1)
        disk["soul"] = _contents(rows)
        return {}

    def fast(rows):
        disk["soul"] = _contents(rows)
        go_on.set()
        return {}

    approve = threading.Thread(target=pl.approve, args=(brain_db, "s", row["id"], slow))
    approve.start()
    assert rendering.wait(5)
    pl.reject(brain_db, "s", row["id"], fast)
    approve.join(5)
    assert brain_db.get_learning(row["id"])["status"] == "rejected"
    assert disk["soul"] == []


def test_a_learned_entry_without_a_kind_is_rendered_as_persona():
    """The service seeds it as persona; rendering from the file dropped it."""
    entry = [{"target": "Tone", "content": "Be brief"}]
    assert "**Tone:** Be brief" in persona._learned_region(entry, "persona")
    assert persona._learned_region(entry, "identity") == ""
