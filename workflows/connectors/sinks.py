"""Connector sinks — persist records via the CRM adapter (FR-3.3).

The ``crm`` sink is intentionally thin: it delegates to
``CRMAdapter.upsert`` so the same connector works against any backend
(SQLite by default, REST/SaaS by swapping ``crm.adapter`` in the profile).
"""

from __future__ import annotations

import logging

from .base import NothingKept, Record

logger = logging.getLogger("clawrange.connectors.sinks")


def crm_sink(records: list[Record], spec: dict, crm) -> int:
    spec = spec or {}
    object_name = spec.get("object", "leads")
    upsert_key = spec.get("upsert_key", "email")
    if not records:
        return 0
    # Not "0 written": a CRM that already has every lead may write none.
    if all(rec.get(upsert_key) in (None, "") for rec in records):
        raise NothingKept(
            f"stored none of {len(records)} rows: none has the upsert key "
            f"'{upsert_key}'; check the column mapping"
        )
    count = crm.upsert(object_name, records, upsert_key)
    keyed = sum(rec.get(upsert_key) not in (None, "") for rec in records)
    if getattr(count, "rejected", 0) == keyed:
        raise NothingKept(f"stored none of {keyed} rows: the CRM rejected each one")
    return count
