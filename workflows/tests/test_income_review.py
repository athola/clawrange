"""Tests for the income_review generator.

The $50 crypto testbed (config/profiles/marketing/income-strategy.md) is
reevaluated weekly.
income_review_generator enqueues a [DRAFT] review task for human
approval — it never trades or calls exchanges — and pings Telegram.
"""

import pytest

import generators


def _pending_descs(*, brain_db) -> list[str]:
    return [t["description"] for t in brain_db.list_tasks(status="pending")]


def test_registered_in_generators():
    assert "income_review" in generators.GENERATORS


@pytest.mark.asyncio
async def test_enqueues_draft_review_task(monkeypatch, brain_db):
    sent = []

    async def fake_notify(text):
        sent.append(text)
        return True

    monkeypatch.setattr("telegram.notify", fake_notify)
    await generators.income_review_generator(brain_db)
    pending = _pending_descs(brain_db=brain_db)
    assert len(pending) == 1
    assert pending[0].startswith(generators.INCOME_REVIEW_DESC)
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
    await generators.income_review_generator(brain_db)
    await generators.income_review_generator(brain_db)
    assert len(_pending_descs(brain_db=brain_db)) == 1
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_task_survives_telegram_failure(monkeypatch, brain_db):
    async def failing_notify(text):
        return False

    monkeypatch.setattr("telegram.notify", failing_notify)
    await generators.income_review_generator(brain_db)
    assert len(_pending_descs(brain_db=brain_db)) == 1


# ─── ledger gating (TR-022) ─────────────────────────────────────────

from ledger import store as ledger_store  # noqa: E402
from tenant_profile import Profile  # noqa: E402

LEDGER = {"books": ["business"], "currency": "USD", "max_amount": 100000}


@pytest.fixture()
def gated(monkeypatch):
    sent: list[str] = []

    async def fake_notify(text):
        sent.append(text)
        return True

    monkeypatch.setattr("telegram.notify", fake_notify)
    monkeypatch.setattr(
        "tenant_profile.load_profile",
        lambda *a, **k: Profile(name="t", raw={"ledger": LEDGER}),
    )
    return sent


def _log(brain_db, **over):
    fields = {
        "effective_date": "2026-11-20",
        "book": "business",
        "kind": "income",
        "amount_minor": 45000,
        "counterparty": "secretclient",
        "note": "private note",
    }
    fields.update(over)
    ledger_store.insert(brain_db, **fields)


@pytest.mark.asyncio
async def test_no_entries_nudges_instead_of_queueing(gated, brain_db):
    await generators.income_review_generator(brain_db)
    assert _pending_descs(brain_db=brain_db) == []
    assert len(gated) == 1
    assert "No ledger entries since" in gated[0]
    assert "/ledger add" in gated[0]


@pytest.mark.asyncio
async def test_new_entries_queue_review_with_aggregates_only(gated, brain_db):
    _log(brain_db)
    _log(brain_db, kind="expense", amount_minor=1250, counterparty="hosting")
    await generators.income_review_generator(brain_db)
    [desc] = _pending_descs(brain_db=brain_db)
    assert desc.startswith(generators.INCOME_REVIEW_DESC)
    assert "income $450.00" in desc and "net $437.50" in desc
    assert "2 entries" in desc
    assert "secretclient" not in desc and "private note" not in desc
    assert "hosting" not in desc


@pytest.mark.asyncio
async def test_cutoff_is_the_last_review(gated, brain_db):
    _log(brain_db)
    await generators.income_review_generator(brain_db)
    [task] = brain_db.list_tasks(status="pending")
    brain_db.complete_task(task["id"], "reviewed")
    gated.clear()
    # Nothing new since that review: nudge, no second task.
    await generators.income_review_generator(brain_db)
    assert _pending_descs(brain_db=brain_db) == []
    assert "No ledger entries since" in gated[0]
    _log(brain_db, amount_minor=100)
    await generators.income_review_generator(brain_db)
    [desc] = _pending_descs(brain_db=brain_db)
    assert "income $1.00" in desc and "1 entries" in desc


@pytest.mark.asyncio
async def test_pending_review_still_blocks_when_gated(gated, brain_db):
    _log(brain_db)
    await generators.income_review_generator(brain_db)
    _log(brain_db)
    await generators.income_review_generator(brain_db)
    assert len(_pending_descs(brain_db=brain_db)) == 1


@pytest.mark.asyncio
async def test_records_status_and_names_the_stuck_review(monkeypatch, brain_db):
    async def fake_notify(text):
        return True

    monkeypatch.setattr("telegram.notify", fake_notify)
    brain_db.upsert_schedule("rev", "R", "income_review", "0 16 * * sun")
    await generators.income_review_generator(brain_db, schedule_id="rev")
    first = brain_db.get_schedule("rev")["last_status"]
    assert first in ("queued review",) or first.startswith("nudged:")
    if first == "queued review":
        # The next week finds the first review still pending and says so.
        await generators.income_review_generator(brain_db, schedule_id="rev")
        second = brain_db.get_schedule("rev")["last_status"]
        assert second.startswith("skipped: the review queued ")
        assert second.endswith("is still pending")
