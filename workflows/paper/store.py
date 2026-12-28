"""Paper store: the SQLite shell for ``paper_events`` (TR-023).

Same discipline as ``ledger/store.py``: public functions hold
``BrainDB.lock`` for the whole call, and each batch reads the previous
hash and inserts in one transaction, all or nothing. The table and its
append-only triggers are created by ``brain_db._create_paper_tables``.
"""

from __future__ import annotations

import functools
import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from clock import utcnow_iso
from paper.models import canonical_json, sha256_hex


class DuplicateEvent(RuntimeError):
    """A strict insert met an event that is already stored."""


_FIELDS = ("entry_ts", "track", "rule_hash", "bar_date", "event", "payload")


def _chain(row: Mapping[str, Any], prev_hash: str) -> str:
    return sha256_hex(
        canonical_json({**{f: row[f] for f in _FIELDS}, "prev": prev_hash})
    )


def _last_hash(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT hash FROM paper_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row[0] if row else ""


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
            prev = _last_hash(conn)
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
        "SELECT id, bar_date, event, payload FROM paper_events"
        " WHERE track=? ORDER BY id",
        (track,),
    )
    return [
        {"id": i, "bar_date": d, "event": e, "payload": json.loads(p)}
        for i, d, e, p in cur.fetchall()
    ]


def _tracks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT track, rule_hash, bar_date FROM paper_events"
        " WHERE event='register' ORDER BY id"
    )
    return [{"track": t, "rule_hash": h, "start": d} for t, h, d in cur.fetchall()]


def _verify_chain(conn: sqlite3.Connection) -> dict[str, Any]:
    """Recompute every hash in id order; report the first broken row.

    The chain alone cannot show that the newest rows were removed, so the
    last id is also checked against SQLite's own counter. That catches a
    deletion, not a restored older database or an edited counter.
    """
    cols = ", ".join(_FIELDS)
    cur = conn.execute(
        f"SELECT id, {cols}, prev_hash, hash FROM paper_events ORDER BY id"
    )
    prev = ""
    count = newest = 0
    for record in cur.fetchall():
        row = dict(zip(("id", *_FIELDS, "prev_hash", "hash"), record, strict=True))
        if row["prev_hash"] != prev or _chain(row, prev) != row["hash"]:
            return {"ok": False, "broken_id": row["id"], "rows": count}
        prev, newest = row["hash"], row["id"]
        count += 1
    issued = conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'paper_events'"
    ).fetchone()
    if issued and issued[0] > newest:
        return {"ok": False, "broken_id": newest + 1, "rows": count}
    return {"ok": True, "rows": count}


def _brain_locked(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapper(db: Any, *args: Any, **kwargs: Any) -> Any:
        with db.lock:
            return fn(db.conn, *args, **kwargs)

    return wrapper


insert_events = _brain_locked(_insert_events)
events = _brain_locked(_events)
tracks = _brain_locked(_tracks)
verify_chain = _brain_locked(_verify_chain)
