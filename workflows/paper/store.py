"""Paper store: the SQLite shell for ``paper_events`` (TR-023).

Same discipline as ``ledger/store.py``: public functions hold
``BrainDB.lock`` for the whole call, and each batch reads the previous
hash and inserts in one transaction, all or nothing. The table and its
append-only triggers are created by ``brain_db._create_paper_tables``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

from chain_store import brain_locked, last_hash, verify
from clock import utcnow_iso
from paper.models import canonical_json, sha256_hex


class DuplicateEvent(RuntimeError):
    """A strict insert met an event that is already stored."""


_FIELDS = ("entry_ts", "track", "rule_hash", "bar_date", "event", "payload")


def _chain(row: Mapping[str, Any], prev_hash: str) -> str:
    return sha256_hex(
        canonical_json({**{f: row[f] for f in _FIELDS}, "prev": prev_hash})
    )


def _insert_events(
    conn: sqlite3.Connection,
    events: Iterable[Mapping[str, Any]],
    *,
    strict: bool = False,
) -> dict[str, int]:
    """Append events; a (track, bar_date, event) already stored is skipped,
    or with ``strict`` raises DuplicateEvent and nothing is written."""
    rows = [
        {
            "entry_ts": utcnow_iso(),
            "track": e["track"],
            "rule_hash": e["rule_hash"],
            "bar_date": e["bar_date"],
            "event": e["event"],
            # Serialize before the transaction: a float fails with nothing written.
            "payload": canonical_json(e["payload"]),
        }
        for e in events
    ]
    inserted = duplicates = 0
    try:
        for row in rows:
            if conn.execute(
                "SELECT 1 FROM paper_events WHERE track=? AND bar_date=? AND event=?",
                (row["track"], row["bar_date"], row["event"]),
            ).fetchone():
                if strict:
                    raise DuplicateEvent(
                        f"{row['track']} {row['bar_date']} {row['event']} "
                        "is already stored"
                    )
                duplicates += 1
                continue
            prev = last_hash(conn, "paper_events")
            conn.execute(
                f"INSERT INTO paper_events ({', '.join(_FIELDS)}, prev_hash, hash)"
                f" VALUES ({', '.join('?' for _ in _FIELDS)}, ?, ?)",
                (*(row[f] for f in _FIELDS), prev, _chain(row, prev)),
            )
            inserted += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"inserted": inserted, "duplicates": duplicates}


def _events(conn: sqlite3.Connection, track: str) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT id, entry_ts, bar_date, event, payload FROM paper_events"
        " WHERE track=? ORDER BY id",
        (track,),
    )
    return [
        {
            "id": i,
            "entry_ts": ts,
            "bar_date": d,
            "event": e,
            "payload": json.loads(p),
        }
        for i, ts, d, e, p in cur.fetchall()
    ]


def _tracks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT id, track, rule_hash, bar_date FROM paper_events"
        " WHERE event='register' ORDER BY id"
    )
    return [
        {"id": i, "track": t, "rule_hash": h, "start": d}
        for i, t, h, d in cur.fetchall()
    ]


def _verify_chain(conn: sqlite3.Connection) -> dict[str, Any]:
    """Recompute every hash in id order; report the first bad or missing row."""
    cols = ("id", *_FIELDS, "prev_hash", "hash")
    cur = conn.execute(f"SELECT {', '.join(cols)} FROM paper_events ORDER BY id")
    ok, rows, bad_id = verify(
        conn, "paper_events", (dict(zip(cols, r, strict=True)) for r in cur), _chain
    )
    result = {"ok": ok, "rows": rows}
    return result if ok else {**result, "broken_id": bad_id}


insert_events = brain_locked(_insert_events)
events = brain_locked(_events)
tracks = brain_locked(_tracks)
verify_chain = brain_locked(_verify_chain)
