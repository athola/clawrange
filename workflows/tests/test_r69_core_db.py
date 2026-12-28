"""Brain database: failed writes, graph search, keyword search errors."""

import sqlite3

import pytest

# ─── Failed writes ────────────────────────────────────────────────


def _writable_by_others(db) -> bool:
    other = sqlite3.connect(db._db_path, timeout=0.1)
    try:
        other.execute("CREATE TABLE IF NOT EXISTS probe (a)")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        other.close()


def test_failed_write_closes_its_transaction(db):
    db.upsert_schedule("a", "morning", "custom_scan", "0 9 * * *")
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_schedule("b", "morning", "custom_scan", "0 9 * * *")
    assert not db._conn.in_transaction
    assert _writable_by_others(db)


def test_half_done_write_is_not_committed_by_the_next_method(db, monkeypatch):
    """add_research_finding writes two rows; the second one failing must
    take the first with it."""
    session = db.create_research_session("t", ["code"])
    db._conn.execute(
        "CREATE TRIGGER boom BEFORE UPDATE ON research_sessions"
        " BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        db.add_research_finding(session["id"], "s", "code", "t", "u", 1.0, "x")
    db.create_task("next write commits")
    assert db.get_research_session(session["id"])["findings"] == []


def test_nested_failure_leaves_the_callers_transaction_to_the_caller(db):
    """A holder of db.lock with its own open transaction decides its fate."""
    with db.lock:
        db.conn.execute(
            "INSERT INTO source_marks (name, value, updated_at) VALUES ('m','1','x')"
        )
        with pytest.raises(ValueError):
            db.claim_task("missing")
        assert db.conn.in_transaction
        db.conn.commit()
    assert db.get_mark("m") == "1"
