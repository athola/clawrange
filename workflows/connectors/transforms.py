"""Connector transforms — map/clean raw rows into CRM records (FR-3.2).

``leads_clean`` renames source columns to CRM fields via ``mapping``, trims
whitespace, leaves out blank values (a blank cell must not erase what the
CRM already holds), drops rows missing any ``required`` field, turns
``created_at`` into ISO 8601 UTC, then merges rows with the same
``dedup_key`` (the last value of each field wins, case-insensitive; rows
without the key are kept as-is). A record left without a ``created_at`` gets
now. ``status`` is left unset unless the source supplies it: the CRM schema
defaults new leads to ``new``, and setting it here would reset worked leads
on every sync.

A row whose ``created_at`` is neither ISO nor ``MM/DD/YYYY`` (with an
optional time) is dropped and counted in the log: stored as it came, it
would be missing from every date-range report. A slash date is always read
month first, and a time without an offset as UTC.

``passthrough`` is the identity transform for connectors whose source
already emits CRM-shaped rows.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from clock import utcnow_iso

from .base import Record

logger = logging.getLogger("clawrange.connectors.transforms")


def passthrough(rows: list[Record], spec: dict) -> list[Record]:
    return list(rows)


_US_DATE_FORMATS = (
    "%m/%d/%Y",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %I:%M %p",
    "%m/%d/%Y %I:%M:%S %p",
)


def _parse_created(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in _US_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _iso_utc(value: object) -> str | None:
    """``value`` as the timestamp format the stores write, or None."""
    when = _parse_created(str(value))
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    try:
        return when.astimezone(UTC).isoformat()
    except OverflowError:  # a placeholder such as 9999-12-31 with an offset
        return None


def leads_clean(rows: list[Record], spec: dict) -> list[Record]:
    spec = spec or {}
    mapping = spec.get("mapping") or {}
    required = spec.get("required") or []
    dedup_key = spec.get("dedup_key")

    cleaned: list[Record] = []
    undated = 0
    for raw in rows:
        if mapping:
            rec: Record = {
                dest: raw[src] for src, dest in mapping.items() if src in raw
            }
        else:
            rec = dict(raw)
        rec = {k: (v.strip() if isinstance(v, str) else v) for k, v in rec.items()}
        rec = {k: v for k, v in rec.items() if v not in (None, "")}
        if any(not rec.get(field) for field in required):
            continue

        if "created_at" in rec:
            created = _iso_utc(rec["created_at"])
            if created is None:
                undated += 1
                continue
            rec["created_at"] = created
        cleaned.append(rec)
    if undated:
        logger.warning(
            "leads_clean: dropped %d rows with an unreadable created_at", undated
        )

    if dedup_key:
        deduped: dict = {}
        unkeyed: list[Record] = []
        for rec in cleaned:
            key = rec.get(dedup_key)
            if key in (None, ""):
                # Rows lacking the key are distinct, not one row under None.
                unkeyed.append(rec)
                continue
            fold = str(key).casefold()
            # Merged: a later row's blank cell must not drop an earlier value.
            deduped[fold] = {**deduped.get(fold, {}), **rec}
        cleaned = list(deduped.values()) + unkeyed

    # After the merge, so "now" never replaces a repeated row's real date.
    now = utcnow_iso()
    return [{"created_at": now, **rec} for rec in cleaned]
