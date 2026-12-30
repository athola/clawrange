"""Ledger store: the SQLite shell around ``ledger.models``.

Public functions take the ``BrainDB`` and hold its RLock (``BrainDB.lock``)
for the whole call, the same lock every BrainDB method takes. The
connection is shared by request handlers and the scheduler, so a commit
or rollback here must never land in the middle of another writer's
transaction. The table and its append-only triggers are created by
``brain_db._create_ledger_tables``. Every insert reads the previous row's hash and
writes its own in one transaction.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any

from chain_store import brain_locked, last_hash, verify
from clock import utcnow_iso
from ledger import models
from ledger.models import LedgerError

_COLUMNS = ("id", *models.CANONICAL_FIELDS, "prev_hash", "hash")
_SELECT = f"SELECT {', '.join(_COLUMNS)} FROM ledger_entries"


def _as_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(zip(_COLUMNS, row, strict=True)) if row is not None else None


def _insert_row(conn: sqlite3.Connection, row: dict[str, Any]) -> int:
    """Chain and insert one complete row; caller owns the transaction."""
    prev = last_hash(conn, "ledger_entries")
    digest = models.chain_hash(row, prev_hash=prev)
    fields = (*models.CANONICAL_FIELDS, "prev_hash", "hash")
    cur = conn.execute(
        f"INSERT INTO ledger_entries ({', '.join(fields)})"
        f" VALUES ({', '.join('?' for _ in fields)})",
        (*(row.get(f) for f in models.CANONICAL_FIELDS), prev, digest),
    )
    return int(cur.lastrowid or 0)


def _is_duplicate(conn: sqlite3.Connection, source: str, source_id: str | None) -> bool:
    if source_id is None:
        return False
    return (
        conn.execute(
            "SELECT 1 FROM ledger_entries WHERE source = ? AND source_id = ?",
            (source, source_id),
        ).fetchone()
        is not None
    )


def _new_row(**fields: Any) -> dict[str, Any]:
    row = dict.fromkeys(models.CANONICAL_FIELDS)
    row.update(currency="USD", source="chat", entry_ts=utcnow_iso())
    row.update({k: v for k, v in fields.items() if v is not None})
    return row


def _insert(
    conn: sqlite3.Connection,
    *,
    effective_date: str,
    book: str,
    kind: str,
    amount_minor: int,
    counterparty: str,
    currency: str = "USD",
    qty: str | None = None,
    category: str | None = None,
    note: str | None = None,
    source: str = "chat",
    source_id: str | None = None,
) -> dict[str, Any]:
    """Append one entry; ``{"status": "inserted"|"duplicate", "id": ...}``."""
    if kind not in models.KINDS:
        raise LedgerError(f"kind must be one of {', '.join(models.KINDS)}")
    row = _new_row(
        effective_date=effective_date,
        book=book,
        kind=kind,
        amount_minor=amount_minor,
        counterparty=counterparty,
        currency=currency,
        qty=qty,
        category=category,
        note=note,
        source=source,
        source_id=source_id,
    )
    try:
        if _is_duplicate(conn, source, source_id):
            return {"status": "duplicate", "id": None}
        new_id = _insert_row(conn, row)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"status": "inserted", "id": new_id}


def _get(conn: sqlite3.Connection, entry_id: int) -> dict[str, Any] | None:
    return _as_dict(conn.execute(f"{_SELECT} WHERE id = ?", (entry_id,)).fetchone())


def _reverse(
    conn: sqlite3.Connection, entry_id: int, *, today: date | None = None
) -> dict[str, Any]:
    """Append a reversal of ``entry_id``: same kind, amount and qty."""
    try:
        original = _get(conn, entry_id)
        if original is None:
            raise LedgerError(f"no entry {entry_id}")
        if original["reverses_id"] is not None:
            raise LedgerError(f"entry {entry_id} is a reversal; log a new entry")
        if conn.execute(
            "SELECT 1 FROM ledger_entries WHERE reverses_id = ?", (entry_id,)
        ).fetchone():
            raise LedgerError(f"entry {entry_id} is already reversed")
        row = _new_row(
            **{
                k: original[k]
                for k in (
                    "book",
                    "kind",
                    "amount_minor",
                    "currency",
                    "qty",
                    "counterparty",
                    "category",
                )
            },
            effective_date=(today or date.today()).isoformat(),
            note=f"reverses #{entry_id}",
            reverses_id=entry_id,
        )
        new_id = _insert_row(conn, row)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"status": "inserted", "id": new_id}


def _list_recent(conn: sqlite3.Connection, *, limit: int) -> list[dict[str, Any]]:
    rows = conn.execute(f"{_SELECT} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [d for r in rows if (d := _as_dict(r)) is not None]


def _verify_chain(conn: sqlite3.Connection) -> dict[str, Any]:
    """Recompute every hash in id order; report the first bad or missing row."""
    cur = conn.execute(f"{_SELECT} ORDER BY id")
    ok, checked, bad_id = verify(
        conn,
        "ledger_entries",
        (dict(zip(_COLUMNS, r, strict=True)) for r in cur),
        lambda row, prev: models.chain_hash(row, prev_hash=prev),
    )
    result = {"ok": ok, "checked": checked}
    return result if ok else {**result, "first_bad_id": bad_id}


def _count_since(conn: sqlite3.Connection, since: str) -> int:
    """Entries recorded strictly after ``since`` (an entry_ts)."""
    row = conn.execute(
        "SELECT COUNT(*) FROM ledger_entries WHERE entry_ts > ?", (since,)
    ).fetchone()
    return int(row[0])


def _totals(conn: sqlite3.Connection, *, since: str | None) -> dict[str, dict]:
    """Per-book aggregates of entries recorded after ``since`` (all if None)."""
    if since is None:
        rows = conn.execute(_SELECT).fetchall()
    else:
        rows = conn.execute(f"{_SELECT} WHERE entry_ts > ?", (since,)).fetchall()
    return models.aggregate(d for r in rows if (d := _as_dict(r)) is not None)


def _month_totals(conn: sqlite3.Connection, month: str) -> dict[str, dict]:
    """Per-book aggregates for ``YYYY-MM`` by effective date."""
    rows = conn.execute(
        f"{_SELECT} WHERE substr(effective_date, 1, 7) = ?", (month,)
    ).fetchall()
    return models.aggregate(d for r in rows if (d := _as_dict(r)) is not None)


def _import_row(
    raw: Mapping[str, Any], *, source: str, book: str, max_amount: int, currency: str
) -> dict[str, Any]:
    """Validate one importer row into a complete store row."""
    source_id = raw.get("source_id")
    if not isinstance(source_id, str) or not source_id.strip():
        raise LedgerError("imported rows need a source_id (for dedupe)")
    kind = raw.get("kind")
    if kind not in models.KINDS:
        raise LedgerError(f"kind must be one of {', '.join(models.KINDS)}")
    if kind == "hours":
        qty: str | None = models.parse_hours(str(raw.get("hours", "")))
        amount_minor = 0
    else:
        qty = None
        amount_minor = models.parse_amount(
            str(raw.get("amount", "")), max_amount=max_amount
        )
    when = raw.get("effective_date")
    if when is None:  # parse_effective_date would say today
        raise LedgerError("imported rows need an effective_date")
    return _new_row(
        effective_date=models.parse_effective_date(when, today=date.today()),
        book=book,
        kind=kind,
        amount_minor=amount_minor,
        currency=currency,
        qty=qty,
        counterparty=models.check_alias(str(raw.get("counterparty", ""))),
        category=models.check_category(raw.get("category")),
        note=models.check_note(raw.get("note")),
        source=f"import:{source}",
        source_id=source_id.strip(),
    )


def _import_rows(
    conn: sqlite3.Connection,
    rows: Iterable[Mapping[str, Any]],
    *,
    source: str,
    book: str,
    max_amount: int,
    currency: str = "USD",
) -> dict[str, Any]:
    """The importer seam for bank adapters (slice 2). Invalid rows are
    reported and skipped; valid rows land in one transaction, all or none.
    ``currency`` is the whole batch's: a statement has one."""
    rejected: list[dict[str, Any]] = []
    valid: list[dict[str, Any]] = []
    for index, raw in enumerate(rows):
        try:
            valid.append(
                _import_row(
                    raw,
                    source=source,
                    book=book,
                    max_amount=max_amount,
                    currency=currency,
                )
            )
        except LedgerError as exc:
            rejected.append({"index": index, "reason": str(exc)})
        except (AttributeError, TypeError):  # a value of the wrong type
            rejected.append({"index": index, "reason": "malformed row"})
    inserted = duplicates = 0
    try:
        for row in valid:
            if _is_duplicate(conn, row["source"], row["source_id"]):
                duplicates += 1
                continue
            _insert_row(conn, row)
            inserted += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"inserted": inserted, "duplicates": duplicates, "rejected": rejected}


insert = brain_locked(_insert)
get = brain_locked(_get)
reverse = brain_locked(_reverse)
list_recent = brain_locked(_list_recent)
verify_chain = brain_locked(_verify_chain)
count_since = brain_locked(_count_since)
totals = brain_locked(_totals)
month_totals = brain_locked(_month_totals)
import_rows = brain_locked(_import_rows)
