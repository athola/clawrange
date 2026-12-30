"""paper.store: append-only paper_events with its own hash chain."""

import sqlite3
from decimal import Decimal

import pytest

from paper import store
from paper.models import PaperError


def _ev(bar_date, event="mark", **payload):
    return {
        "track": "t@abc",
        "rule_hash": "h" * 64,
        "bar_date": bar_date,
        "event": event,
        "payload": payload or {"value_cents": 5000},
    }


def test_insert_and_list(brain_db):
    out = store.insert_events(brain_db, [_ev("2026-01-01"), _ev("2026-01-08")])
    assert out == {"inserted": 2, "duplicates": 0}
    rows = store.events(brain_db, "t@abc")
    assert [r["bar_date"] for r in rows] == ["2026-01-01", "2026-01-08"]
    assert rows[0]["payload"] == {"value_cents": 5000}


def test_duplicate_track_bar_event_is_skipped(brain_db):
    store.insert_events(brain_db, [_ev("2026-01-01")])
    out = store.insert_events(
        brain_db, [_ev("2026-01-01"), _ev("2026-01-01", "signal")]
    )
    assert out == {"inserted": 1, "duplicates": 1}


def test_append_only(brain_db):
    store.insert_events(brain_db, [_ev("2026-01-01")])
    for sql in ("UPDATE paper_events SET bar_date='x'", "DELETE FROM paper_events"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            brain_db.conn.execute(sql)
    brain_db.conn.rollback()


def test_chain_verifies_and_detects_tamper(brain_db):
    store.insert_events(brain_db, [_ev("2026-01-01"), _ev("2026-01-08")])
    assert store.verify_chain(brain_db) == {"ok": True, "rows": 2}
    conn = brain_db.conn
    conn.execute("DROP TRIGGER paper_no_update")
    conn.execute("UPDATE paper_events SET payload='{}' WHERE id=1")
    conn.commit()
    assert store.verify_chain(brain_db)["broken_id"] == 1


def test_floats_rejected_and_decimals_stored_as_text(brain_db):
    with pytest.raises(PaperError):
        store.insert_events(brain_db, [_ev("2026-01-01", price=1.5)])
    assert store.events(brain_db, "t@abc") == []
    store.insert_events(brain_db, [_ev("2026-01-01", price=Decimal("1.50"))])
    assert store.events(brain_db, "t@abc")[0]["payload"] == {"price": "1.50"}


def test_tracks_lists_registered(brain_db):
    store.insert_events(brain_db, [_ev("2026-01-01", "register", spec={})])
    assert store.tracks(brain_db) == [
        {"id": 1, "track": "t@abc", "rule_hash": "h" * 64, "start": "2026-01-01"}
    ]


def test_strict_insert_writes_nothing_when_one_event_is_stored(brain_db):
    def ev(day):
        return {
            "track": "t@1",
            "rule_hash": "h",
            "bar_date": day,
            "event": "mark",
            "payload": {"value_cents": 1},
        }

    store.insert_events(brain_db, [ev("2026-01-01")])
    with pytest.raises(store.DuplicateEvent):
        store.insert_events(brain_db, [ev("2026-01-08"), ev("2026-01-01")], strict=True)
    assert [e["bar_date"] for e in store.events(brain_db, "t@1")] == ["2026-01-01"]
    assert store.verify_chain(brain_db)["ok"]
