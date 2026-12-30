"""What the append-only, hash-chained tables share: the brain's lock, the
last hash and the tamper check. Each store keeps its own fields and hash
function (``ledger/store.py``, ``paper/store.py``)."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from typing import Any

Digest = Callable[[Mapping[str, Any], str], str]


def brain_locked(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Public form: ``fn(db, ...)`` runs ``fn(db.conn, ...)`` under db.lock."""

    @functools.wraps(fn)
    def wrapper(db: Any, *args: Any, **kwargs: Any) -> Any:
        with db.lock:
            return fn(db.conn, *args, **kwargs)

    return wrapper


def last_hash(conn: sqlite3.Connection, table: str) -> str:
    row = conn.execute(f"SELECT hash FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
    return row[0] if row else ""


def verify(
    conn: sqlite3.Connection,
    table: str,
    rows: Iterable[Mapping[str, Any]],
    digest: Digest,
) -> tuple[bool, int, int | None]:
    """Recompute every hash of ``rows`` (in id order): whether the chain
    holds, how many rows were good, and the first bad or missing id.

    The hashes alone cannot show that the newest rows were removed, so ids
    must run 1, 2, 3 without a gap (SQLite takes back the id of a refused or
    rolled-back insert) and end at SQLite's own counter. That catches a
    deletion, not a restored older database or an edited counter.
    """
    prev = ""
    good = 0
    for row in rows:
        if row["id"] != good + 1:
            return False, good, good + 1
        if row["prev_hash"] != prev or row["hash"] != digest(row, prev):
            return False, good, row["id"]
        prev = row["hash"]
        good += 1
    issued = conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)
    ).fetchone()
    if issued and issued[0] > good:
        return False, good, good + 1
    return True, good, None
