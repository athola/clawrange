"""CRM jobs: run a profile connector into the CRM, and the CRM digest.

Not the top-level ``crm`` package, which holds the adapters and queries.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import rundown
import telegram
import tenant_profile
from connectors import run_connector
from connectors.base import ConnectorBusy, failure_text
from crm import get_adapter
from generators import common

logger = logging.getLogger("clawrange.generators")


# ─── CRM generators (lead-crm profile) ───────────────────────────────


def _crm_for(profile, crm):
    """Resolve a CRM adapter: prefer the injected one, else build from profile.

    Returns ``None`` (graceful) when the profile defines no CRM, mirroring
    the marketing scanners — a missing backend disables the feature rather
    than crashing the heartbeat.
    """
    if crm is not None:
        return crm
    if not (profile and profile.crm):
        logger.warning("crm generator: profile has no crm configured; skipping")
        return None

    adapter = get_adapter(profile.crm)
    adapter.init()
    return adapter


async def pipeline_generator(
    brain_db,
    connector: str,
    profile=None,
    crm=None,
    schedule_id: str | None = None,
    http_client=None,
    **kwargs,
):
    """Run a profile connector (source->transform->sink) into the CRM (FR-6.1).

    Loads the named connector from the active profile, runs it against the
    CRM adapter, records the schedule status with counts, and (when rows
    were written) posts a one-line Telegram summary. Never auto-crashes the
    heartbeat: unknown connectors / fetch errors degrade to a logged status.
    """

    profile = profile or tenant_profile.load_profile()
    spec = profile.connector(connector)
    now = datetime.now(UTC)

    if spec is None:
        logger.warning("pipeline: connector %r not defined in profile", connector)
        common._record_status(
            brain_db, schedule_id, f"error (unknown connector {connector})", now
        )
        return None

    adapter = _crm_for(profile, crm)
    if adapter is None:
        common._record_status(brain_db, schedule_id, "error (no crm)", now)
        return None

    try:
        # Sync HTTP + SQLite work: keep it off the event loop.
        counts = await asyncio.to_thread(
            run_connector, spec, adapter, http_client=http_client
        )
    except ConnectorBusy as exc:
        common._record_status(brain_db, schedule_id, f"skipped ({exc})", now)
        return None
    except Exception as exc:
        reason = failure_text(exc)
        logger.warning("pipeline: connector %s failed: %s", connector, reason)
        common._record_status(brain_db, schedule_id, f"error ({reason})", now)
        return None

    # Nothing written, nothing sent: a row refused every hour shows in the
    # schedule's status, not as an hourly message.
    rejected = f", {counts['rejected']} rejected" if counts["rejected"] else ""
    delivery = ""
    if counts["written"]:
        sent, total = await telegram.notify_long(
            f"Lead sync ({rundown._escape_md(connector)}): {counts['new']} new, "
            f"{counts['changed']} changed{rejected} "
            f"({counts['fetched']} fetched, {counts['kept']} kept)."
        )
        if sent < total:
            delivery = f"; telegram FAILED {sent}/{total} msgs"
            logger.warning("pipeline: telegram summary delivered %d/%d", sent, total)
    else:
        logger.info("pipeline: %s wrote 0 rows; no telegram summary", connector)

    # Recorded after delivery so the status says whether the summary landed.
    # A failed delivery keeps its own status: the boot catch-up retries it.
    outcome = "error" if rejected and not delivery else "ok"
    status = f"{outcome} ({counts['written']} written{rejected}{delivery})"
    common._record_status(brain_db, schedule_id, status, now)
    return counts


async def crm_digest_generator(
    brain_db,
    queries: list[str] | None = None,
    profile=None,
    crm=None,
    schedule_id: str | None = None,
    **kwargs,
):
    """Run named query templates and deliver a Telegram digest (FR-6.2).

    Each entry in ``queries`` names a ``crm.query_templates`` template; the
    digest renders each result with the same deterministic formatter the
    NL ``answer`` path uses. Unknown templates and per-query errors are
    reported inline rather than raising.
    """
    from crm.query import _format_rows, find_template, run_query

    profile = profile or tenant_profile.load_profile()
    queries = queries or []
    now = datetime.now(UTC)

    adapter = _crm_for(profile, crm)
    if adapter is None:
        common._record_status(brain_db, schedule_id, "error (no crm)", now)
        return None

    templates = profile.query_templates()
    # Escaped: names and lead data hold "_" and "*", and one unpaired mark
    # makes Telegram refuse the whole message as Markdown.
    lines = ["*CRM digest*", ""]
    failed = 0
    for qname in queries:
        template = find_template(templates, qname)
        if template is None:
            failed += 1
            lines.append(rundown._escape_md(f"{qname}: (unknown template)"))
            continue
        try:
            rows = run_query(adapter, template, {})
            lines.append(rundown._escape_md(_format_rows(template, rows)))
        except Exception as exc:
            logger.warning("crm_digest: query %s failed: %s", qname, exc)
            failed += 1
            lines.append(rundown._escape_md(f"{qname}: error ({exc})"))

    digest = "\n".join(lines).strip()

    sent, total = await telegram.notify_long(digest)
    counts = f"{len(queries)} queries" + (f", {failed} failed" if failed else "")
    status = common._delivery_status(sent, total, counts)
    # A failed delivery keeps its own status: the boot catch-up retries it.
    if failed and failed == len(queries) and sent == total:
        status = f"error: no query worked; {status}"
    common._record_status(brain_db, schedule_id, status, now)
    return digest
