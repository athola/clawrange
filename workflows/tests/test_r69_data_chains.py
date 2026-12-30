"""The ledger and paper hash chains: rows written by the version before the
PR #69 review fixes still verify, and removed newest rows are noticed."""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest

from ledger import models, service
from ledger import store as ledger_store
from paper import service as paper_service
from paper import store

_FIRST = "ad428f97d1c24e9f4a1db229e962a45ca8b5a8a04b7e14a1176c8c6612d807bd"
PINNED_ROWS = [
    (
        "2026-12-28T19:54:19.884260+00:00",
        "t@1",
        "h",
        "2026-11-27",
        "register",
        '{"start_cash_cents":5000}',
        "",
        _FIRST,
    ),
    (
        "2026-12-28T19:54:19.884325+00:00",
        "t@1",
        "h",
        "2026-11-27",
        "mark",
        '{"value_cents":5000}',
        _FIRST,
        "9bfbf4402b1ffd0e7faa57abf18351352babf178338b260c186cec7fd82352ec",
    ),
]


def test_a_paper_chain_written_by_an_earlier_version_still_verifies(brain_db):
    """Rows and hashes recorded from the code before these fixes."""
    fields = "entry_ts, track, rule_hash, bar_date, event, payload, prev_hash, hash"
    for row in PINNED_ROWS:
        brain_db.conn.execute(
            f"INSERT INTO paper_events ({fields}) VALUES (?,?,?,?,?,?,?,?)", row
        )
    brain_db.conn.commit()
    assert store.verify_chain(brain_db) == {"ok": True, "rows": len(PINNED_ROWS)}


@pytest.mark.parametrize("keep", [0, 1])
def test_removed_newest_events_are_noticed(brain_db, keep):
    for day in ("2026-11-13", "2026-11-20", "2026-11-27"):
        event = {"track": "t@1", "rule_hash": "h", "bar_date": day}
        store.insert_events(brain_db, [{**event, "event": "mark", "payload": {}}])
    brain_db.conn.execute("DROP TRIGGER paper_no_delete")
    brain_db.conn.execute("DELETE FROM paper_events WHERE id > ?", (keep,))
    brain_db.conn.commit()
    result = store.verify_chain(brain_db)
    assert result == {"ok": False, "broken_id": keep + 1, "rows": keep}
    assert paper_service.chain_problem(brain_db)


def test_removed_events_are_still_noticed_after_a_new_one(brain_db):
    event = {"track": "t@1", "rule_hash": "h", "event": "mark", "payload": {}}
    for day in ("2026-11-13", "2026-11-20", "2026-11-27"):
        store.insert_events(brain_db, [{**event, "bar_date": day}])
    brain_db.conn.execute("DROP TRIGGER paper_no_delete")
    brain_db.conn.execute("DELETE FROM paper_events WHERE id > 1")
    brain_db.conn.commit()
    store.insert_events(brain_db, [{**event, "bar_date": "2026-12-04"}])
    assert store.verify_chain(brain_db) == {"ok": False, "broken_id": 2, "rows": 1}


def test_a_rolled_back_batch_is_not_a_missing_event(brain_db):
    event = {"track": "t@1", "rule_hash": "h", "bar_date": "2026-11-27"}
    mark = {**event, "event": "mark", "payload": {}}
    store.insert_events(brain_db, [mark])
    with pytest.raises(store.DuplicateEvent):
        store.insert_events(
            brain_db, [{**mark, "bar_date": "2026-12-04"}, mark], strict=True
        )
    store.insert_events(brain_db, [{**mark, "bar_date": "2026-12-04"}])
    assert store.verify_chain(brain_db) == {"ok": True, "rows": 2}


LEDGER_ROWS = [
    (
        "2026-12-28T19:54:19.889930+00:00",
        "2026-11-27",
        "business",
        "income",
        45000,
        "USD",
        None,
        "acme",
        None,
        "caf\u00e9",
        "chat",
        None,
        None,
        "",
        "5ff0765c09f9fad871b0f8f105770fa5f6d0d72ef13e35f31cb1dc40b4b07301",
    ),
    (
        "2026-12-28T19:54:19.893957+00:00",
        "2026-11-28",
        "business",
        "hours",
        0,
        "EUR",
        "1.5",
        "acme",
        None,
        None,
        "chat",
        None,
        None,
        "5ff0765c09f9fad871b0f8f105770fa5f6d0d72ef13e35f31cb1dc40b4b07301",
        "6f9f36f75953bf3e7a6d5c539889b6b4588272fef3e0314eba2fed821eea75e8",
    ),
    (
        "2026-12-28T19:54:19.898857+00:00",
        "2026-11-29",
        "business",
        "income",
        45000,
        "USD",
        None,
        "acme",
        None,
        "reverses #1",
        "chat",
        None,
        1,
        "6f9f36f75953bf3e7a6d5c539889b6b4588272fef3e0314eba2fed821eea75e8",
        "e2bfa1e1374e03db3eef38765f6e0edd3d097dafba2b6dfa4fb41352ed0aafda",
    ),
]


def test_a_ledger_chain_written_by_an_earlier_version_still_verifies(brain_db):
    fields = (*models.CANONICAL_FIELDS, "prev_hash", "hash")
    for row in LEDGER_ROWS:
        brain_db.conn.execute(
            f"INSERT INTO ledger_entries ({', '.join(fields)})"
            f" VALUES ({', '.join('?' for _ in fields)})",
            row,
        )
    brain_db.conn.commit()
    assert ledger_store.verify_chain(brain_db) == {"ok": True, "checked": 3}
    # New rows still extend the old chain.
    ledger_store.reverse(brain_db, 2)
    assert ledger_store.verify_chain(brain_db) == {"ok": True, "checked": 4}


def _entry(db, amount, **fields):
    row = {"effective_date": "2026-11-27", "book": "business", "kind": "income"}
    row |= {"amount_minor": amount, "counterparty": "acme", **fields}
    return ledger_store.insert(db, **row)


def test_a_refused_entry_leaves_no_gap(brain_db, monkeypatch):
    """A refused insert gives its id back, so ids without a gap are a fair
    demand: on every way the ledger can refuse a row, the next id follows."""
    _entry(brain_db, 100, source="bank", source_id="a")
    assert _entry(brain_db, 100, source="bank", source_id="a")["id"] is None
    with pytest.raises(sqlite3.IntegrityError):
        _entry(brain_db, 100, book=None)
    with pytest.raises(models.LedgerError):
        ledger_store.reverse(brain_db, 99)
    good = {"source_id": "b", "kind": "income", "amount": "5"}
    good |= {"effective_date": "2026-11-27", "counterparty": "acme"}
    rows = [good, good, {**good, "source_id": ""}]
    ledger_store.import_rows(
        brain_db, rows, source="bank", book="business", max_amount=100
    )
    insert_row = ledger_store._insert_row

    def disk_full(conn, row):
        insert_row(conn, row)
        raise sqlite3.OperationalError("disk full")

    with monkeypatch.context() as m, pytest.raises(sqlite3.OperationalError):
        m.setattr(ledger_store, "_insert_row", disk_full)  # the batch rolls back
        ledger_store.import_rows(
            brain_db,
            [{**good, "source_id": "c"}],
            source="bank",
            book="business",
            max_amount=100,
        )
    assert _entry(brain_db, 100)["id"] == 3
    assert ledger_store.verify_chain(brain_db) == {"ok": True, "checked": 3}


def test_removed_entries_are_still_noticed_after_a_new_one(brain_db):
    for n in (1, 2, 3):
        _entry(brain_db, n)
    brain_db.conn.execute("DROP TRIGGER ledger_no_delete")
    brain_db.conn.execute("DELETE FROM ledger_entries WHERE id > 1")
    brain_db.conn.commit()
    _entry(brain_db, 4)
    result = ledger_store.verify_chain(brain_db)
    assert result == {"ok": False, "checked": 1, "first_bad_id": 2}


@pytest.mark.parametrize("keep", [0, 1])
def test_removed_newest_ledger_entries_are_noticed(brain_db, keep):
    for n in (1, 2, 3):
        _entry(brain_db, n * 100)
    brain_db.conn.execute("DROP TRIGGER ledger_no_delete")
    brain_db.conn.execute("DELETE FROM ledger_entries WHERE id > ?", (keep,))
    brain_db.conn.commit()
    assert ledger_store.verify_chain(brain_db) == {
        "ok": False,
        "checked": keep,
        "first_bad_id": keep + 1,
    }
    cfg = service.LedgerConfig(("business",), "USD", 1000)
    reply = service.handle("verify", db=brain_db, cfg=cfg, today=date(2026, 12, 1))
    assert reply.startswith(f"Chain BROKEN at entry #{keep + 1}")
