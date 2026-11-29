"""Ledger store: append-only table, hash chain, reversals, imports (TR-021)."""

import sqlite3

import pytest

from ledger import store
from ledger.models import LedgerError


def _add(brain_db, **over):
    fields = {
        "effective_date": "2026-11-20",
        "book": "business",
        "kind": "income",
        "amount_minor": 45000,
        "counterparty": "acme",
    }
    fields.update(over)
    return store.insert(brain_db, **fields)


def test_insert_and_list_recent(brain_db):
    first = _add(brain_db)
    second = _add(brain_db, kind="expense", amount_minor=1200, category="tools")
    rows = store.list_recent(brain_db, limit=10)
    assert [r["id"] for r in rows] == [second["id"], first["id"]]
    assert rows[0]["category"] == "tools"
    assert rows[0]["entry_ts"]


def test_update_and_delete_are_refused(brain_db):
    entry = _add(brain_db)
    conn = brain_db.conn
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute(
            "UPDATE ledger_entries SET amount_minor = 1 WHERE id = ?", (entry["id"],)
        )
    conn.rollback()
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM ledger_entries WHERE id = ?", (entry["id"],))
    conn.rollback()
    assert store.list_recent(brain_db, limit=5)[0]["amount_minor"] == 45000


def test_verify_chain_ok_then_detects_tamper(brain_db):
    _add(brain_db)
    bad = _add(brain_db, amount_minor=999)
    _add(brain_db)
    assert store.verify_chain(brain_db) == {"ok": True, "checked": 3}
    conn = brain_db.conn
    # Simulate tampering below the triggers (someone editing the file).
    conn.execute("DROP TRIGGER ledger_no_update")
    conn.execute(
        "UPDATE ledger_entries SET amount_minor = 1 WHERE id = ?", (bad["id"],)
    )
    conn.commit()
    result = store.verify_chain(brain_db)
    assert result["ok"] is False
    assert result["first_bad_id"] == bad["id"]


def test_verify_chain_empty(brain_db):
    assert store.verify_chain(brain_db) == {"ok": True, "checked": 0}


def test_duplicate_source_id_inserts_once(brain_db):
    a = _add(brain_db, source="import:test", source_id="tx-1")
    b = _add(brain_db, source="import:test", source_id="tx-1")
    assert a["status"] == "inserted"
    assert b["status"] == "duplicate"
    assert len(store.list_recent(brain_db, limit=10)) == 1


def test_reverse_copies_and_nets(brain_db):
    hours = _add(brain_db, kind="hours", amount_minor=0, qty="6")
    rev = store.reverse(brain_db, hours["id"])
    row = store.get(brain_db, rev["id"])
    assert row["reverses_id"] == hours["id"]
    assert row["kind"] == "hours" and row["qty"] == "6"
    totals = store.totals(brain_db, since=None)
    assert totals["business"]["hours"] == "0"


def test_reverse_rules(brain_db):
    entry = _add(brain_db)
    rev = store.reverse(brain_db, entry["id"])
    with pytest.raises(LedgerError, match="already reversed"):
        store.reverse(brain_db, entry["id"])
    with pytest.raises(LedgerError, match="reversal"):
        store.reverse(brain_db, rev["id"])
    with pytest.raises(LedgerError, match="no entry"):
        store.reverse(brain_db, 9999)


def test_totals_since_filters_by_entry_ts(brain_db):
    _add(brain_db)
    cutoff = store.list_recent(brain_db, limit=1)[0]["entry_ts"]
    assert store.count_since(brain_db, cutoff) == 0
    _add(brain_db, kind="expense", amount_minor=500)
    assert store.count_since(brain_db, cutoff) == 1
    t = store.totals(brain_db, since=cutoff)
    assert t["business"]["expense_minor"] == 500
    assert t["business"]["income_minor"] == 0


def test_month_totals_use_effective_date(brain_db):
    _add(brain_db, effective_date="2026-10-31")
    _add(brain_db, effective_date="2026-11-01", amount_minor=100)
    t = store.month_totals(brain_db, "2026-11")
    assert t["business"]["income_minor"] == 100


def _rows():
    return [
        {
            "effective_date": "2026-11-01",
            "kind": "income",
            "amount": "450",
            "counterparty": "acme",
            "source_id": "a",
        },
        {
            "effective_date": "2026-11-02",
            "kind": "expense",
            "amount": "12.50",
            "counterparty": "hosting",
            "category": "infra",
            "source_id": "b",
        },
    ]


def test_import_rows_is_idempotent(brain_db):
    first = store.import_rows(
        brain_db, _rows(), source="test", book="business", max_amount=100000
    )
    again = store.import_rows(
        brain_db, _rows(), source="test", book="business", max_amount=100000
    )
    assert first == {"inserted": 2, "duplicates": 0, "rejected": []}
    assert again == {"inserted": 0, "duplicates": 2, "rejected": []}
    assert store.verify_chain(brain_db)["ok"]


def test_import_rows_rejects_bad_rows_keeps_good(brain_db):
    rows = _rows() + [
        {
            "effective_date": "2026-11-03",
            "kind": "income",
            "amount": "-5",
            "counterparty": "acme",
            "source_id": "c",
        },
        {
            "effective_date": "2026-11-03",
            "kind": "income",
            "amount": "5",
            "counterparty": "acme",
        },
    ]
    result = store.import_rows(
        brain_db, rows, source="test", book="business", max_amount=100000
    )
    assert result["inserted"] == 2
    assert [r["index"] for r in result["rejected"]] == [2, 3]
    assert "source_id" in result["rejected"][1]["reason"]


def test_import_rows_is_atomic_on_store_failure(brain_db, monkeypatch):
    calls = {"n": 0}
    real = store._insert_row

    def flaky(conn, row):
        calls["n"] += 1
        if calls["n"] == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, row)

    monkeypatch.setattr(store, "_insert_row", flaky)
    with pytest.raises(sqlite3.OperationalError):
        store.import_rows(
            brain_db, _rows(), source="test", book="business", max_amount=100000
        )
    assert store.list_recent(brain_db, limit=10) == []


def test_store_waits_for_the_brain_lock(brain_db):
    """A ledger write never commits or rolls back inside another writer's
    transaction: it takes the same RLock every BrainDB method holds."""
    import threading

    done = threading.Event()

    def writer():
        _add(brain_db)
        done.set()

    with brain_db.lock:
        t = threading.Thread(target=writer)
        t.start()
        assert not done.wait(0.3)
    t.join(timeout=5)
    assert done.is_set()
