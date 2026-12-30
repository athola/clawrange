"""Tests for the income_review generator.

The $50 crypto testbed (config/profiles/marketing/income-strategy.md) is
reevaluated weekly.
income_review_generator enqueues a [DRAFT] review task for human
approval — it never trades or calls exchanges — and pings Telegram.
"""

from unittest.mock import AsyncMock

import pytest

from generators import GENERATORS, money
from tests.helpers import LEDGER_BLOCK, log_ledger_entry, pending_descs


def test_registered_in_generators():
    assert "income_review" in GENERATORS


@pytest.mark.asyncio
async def test_enqueues_draft_review_task(monkeypatch, brain_db):
    sent = []

    async def fake_notify(text):
        sent.append(text)
        return True

    monkeypatch.setattr("telegram.notify", fake_notify)
    await money.income_review_generator(brain_db)
    pending = pending_descs(brain_db=brain_db)
    assert len(pending) == 1
    assert pending[0].startswith(money.INCOME_REVIEW_DESC)
    # Review checklist rides in the task description so the agent
    # claiming it needs no other context.
    assert "P&L" in pending[0]
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_skips_when_review_already_pending(monkeypatch, brain_db):
    sent = []

    async def fake_notify(text):
        sent.append(text)
        return True

    monkeypatch.setattr("telegram.notify", fake_notify)
    await money.income_review_generator(brain_db)
    await money.income_review_generator(brain_db)
    assert len(pending_descs(brain_db=brain_db)) == 1
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_task_survives_telegram_failure(monkeypatch, brain_db):
    async def failing_notify(text):
        return False

    monkeypatch.setattr("telegram.notify", failing_notify)
    await money.income_review_generator(brain_db)
    assert len(pending_descs(brain_db=brain_db)) == 1


@pytest.mark.asyncio
async def test_one_review_reads_the_profile_once(monkeypatch, brain_db):
    """An edit between two reads would mix two versions in one review."""
    loads = []

    def load(name=None):
        loads.append(name)
        return Profile(name="t", raw={"income_review": {"checklist": "Mine."}})

    monkeypatch.setattr("tenant_profile.load_profile", load)
    monkeypatch.setattr("telegram.notify", AsyncMock(return_value=True))
    await money.income_review_generator(brain_db, profile_name="t")
    assert loads == ["t"]
    assert "Mine." in pending_descs(brain_db=brain_db)[0]


# ─── ledger gating (TR-022) ─────────────────────────────────────────

from tenant_profile import Profile  # noqa: E402


@pytest.fixture()
def gated(monkeypatch):
    sent: list[str] = []

    async def fake_notify(text):
        sent.append(text)
        return True

    monkeypatch.setattr("telegram.notify", fake_notify)
    monkeypatch.setattr(
        "tenant_profile.load_profile",
        lambda *a, **k: Profile(name="t", raw={"ledger": LEDGER_BLOCK}),
    )
    return sent


@pytest.mark.asyncio
async def test_no_entries_nudges_instead_of_queueing(gated, brain_db):
    await money.income_review_generator(brain_db)
    assert pending_descs(brain_db=brain_db) == []
    assert len(gated) == 1
    assert "No ledger entries yet" in gated[0]
    assert "/ledger add" in gated[0]


@pytest.mark.asyncio
async def test_new_entries_queue_review_with_aggregates_only(gated, brain_db):
    log_ledger_entry(brain_db)
    log_ledger_entry(
        brain_db, kind="expense", amount_minor=1250, counterparty="hosting"
    )
    await money.income_review_generator(brain_db)
    [desc] = pending_descs(brain_db=brain_db)
    assert desc.startswith(money.INCOME_REVIEW_DESC)
    assert "income $450.00" in desc and "net $437.50" in desc
    assert "2 entries" in desc
    assert "secretclient" not in desc and "private note" not in desc
    assert "hosting" not in desc


@pytest.mark.asyncio
async def test_cutoff_is_the_last_review(gated, brain_db):
    log_ledger_entry(brain_db)
    await money.income_review_generator(brain_db)
    [task] = brain_db.list_tasks(status="pending")
    brain_db.complete_task(task["id"], "reviewed")
    gated.clear()
    # Nothing new since that review: nudge, no second task.
    await money.income_review_generator(brain_db)
    assert pending_descs(brain_db=brain_db) == []
    assert "No ledger entries since" in gated[0]
    log_ledger_entry(brain_db, amount_minor=100)
    await money.income_review_generator(brain_db)
    [desc] = pending_descs(brain_db=brain_db)
    assert "income $1.00" in desc and "1 entries" in desc


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cancelled", "failed", "blocked"])
async def test_entries_of_an_unfinished_review_reach_the_next_one(
    gated, brain_db, outcome
):
    """GIVEN one review done, then a review that was cancelled or failed
    THEN the next one covers what that review held, and nothing before it."""
    log_ledger_entry(brain_db)
    await money.income_review_generator(brain_db)
    [done] = brain_db.list_tasks(status="pending")
    brain_db.complete_task(done["id"], "reviewed")
    log_ledger_entry(brain_db, amount_minor=100)
    await money.income_review_generator(brain_db)
    [lost] = brain_db.list_tasks(status="pending")
    if outcome == "cancelled":
        brain_db.cancel_task(lost["id"])
    else:
        brain_db.complete_task(lost["id"], "no answer", outcome)
    await money.income_review_generator(brain_db)
    [desc] = pending_descs(brain_db=brain_db)
    assert "income $1.00" in desc and "1 entries" in desc


@pytest.mark.asyncio
async def test_a_review_in_progress_keeps_its_entries(gated, brain_db):
    log_ledger_entry(brain_db)
    await money.income_review_generator(brain_db)
    [task] = brain_db.list_tasks(status="pending")
    brain_db.claim_task(task["id"])
    await money.income_review_generator(brain_db)
    assert pending_descs(brain_db=brain_db) == []


@pytest.mark.asyncio
async def test_the_first_review_covers_old_entries_too(gated, brain_db, monkeypatch):
    monkeypatch.setattr("ledger.store.utcnow_iso", lambda: "2026-01-02T00:00:00+00:00")
    log_ledger_entry(brain_db)
    await money.income_review_generator(brain_db)
    [desc] = pending_descs(brain_db=brain_db)
    assert "Ledger, all entries: " in desc and "income $450.00" in desc


@pytest.mark.asyncio
async def test_pending_review_still_blocks_when_gated(gated, brain_db):
    log_ledger_entry(brain_db)
    await money.income_review_generator(brain_db)
    log_ledger_entry(brain_db)
    await money.income_review_generator(brain_db)
    assert len(pending_descs(brain_db=brain_db)) == 1


@pytest.mark.asyncio
async def test_records_status_and_names_the_stuck_review(monkeypatch, brain_db):
    async def fake_notify(text):
        return True

    monkeypatch.setattr("telegram.notify", fake_notify)
    brain_db.upsert_schedule("rev", "R", "income_review", "0 16 * * sun")
    await money.income_review_generator(brain_db, schedule_id="rev")
    first = brain_db.get_schedule("rev")["last_status"]
    assert first in ("queued review",) or first.startswith("nudged:")
    if first == "queued review":
        # The next week finds the first review still pending and says so.
        await money.income_review_generator(brain_db, schedule_id="rev")
        second = brain_db.get_schedule("rev")["last_status"]
        assert second.startswith("skipped: the review queued ")
        assert second.endswith("is still pending")
