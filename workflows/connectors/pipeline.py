"""Connector pipeline — chain source -> transform -> sink (FR-3.4).

``run_connector`` resolves each stage's kind from the registries, runs them
in order against the supplied CRM adapter, and returns ``{fetched, kept,
written, new, changed, rejected}`` counts. ``written`` is new plus changed: a
lead the CRM already holds as it is counts as neither. ``http_client`` is
injectable so the source stage can be driven by an ``httpx.MockTransport`` in
tests.

One connector runs once at a time, whoever starts it: two runs against a REST
CRM would both miss a new lead and both create it. The second one raises
``ConnectorBusy`` instead of waiting, so no caller can block or deadlock.
"""

from __future__ import annotations

import logging
import threading

from .base import ConnectorBusy, NothingKept

logger = logging.getLogger("clawrange.connectors.pipeline")


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def run_connector(spec: dict, crm, *, http_client=None) -> dict:
    connector_id = str(spec.get("id", "?"))
    with _locks_guard:
        lock = _locks.setdefault(connector_id, threading.Lock())
    if not lock.acquire(blocking=False):
        raise ConnectorBusy(f"connector '{connector_id}' is already syncing")
    try:
        return _run(spec, crm, http_client)
    finally:
        lock.release()


def _run(spec: dict, crm, http_client) -> dict:
    from . import SINKS, SOURCES, TRANSFORMS

    src_spec = spec.get("source") or {}
    source = SOURCES.get(src_spec.get("kind") or "")
    if source is None:
        raise ValueError(f"unknown source kind {src_spec.get('kind')!r}")
    rows = source(src_spec, client=http_client)
    fetched = len(rows)

    tf_spec = spec.get("transform")
    if tf_spec:
        transform = TRANSFORMS.get(tf_spec.get("kind"))
        if transform is None:
            raise ValueError(f"unknown transform kind {tf_spec.get('kind')!r}")
        rows = transform(rows, tf_spec)
    kept = len(rows)
    if fetched and not kept:
        raise NothingKept(
            f"kept none of {fetched} fetched rows; check the column mapping, "
            "the required fields and the created_at format"
        )

    sink_spec = spec.get("sink") or {}
    sink = SINKS.get(sink_spec.get("kind") or "")
    if sink is None:
        raise ValueError(f"unknown sink kind {sink_spec.get('kind')!r}")
    written = sink(rows, sink_spec, crm)

    counts = {"fetched": fetched, "kept": kept, "written": int(written)}
    counts |= {k: getattr(written, k, 0) for k in ("new", "changed", "rejected")}
    logger.info("run_connector %s -> %s", spec.get("id", "?"), counts)
    return counts
