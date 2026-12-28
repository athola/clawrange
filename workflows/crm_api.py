"""CRM HTTP API router (FR-7).

A factory that builds the ``/crm/*`` + ``/healthz/crm`` routes bound to a
specific tenant profile and CRM adapter. ``app.py`` mounts it only when the
active profile defines ``crm``, so a marketing-only deployment exposes none
of these routes. ``llm`` and ``http_client`` are injectable so the NL-query
and connector-sync paths are testable offline.
"""

from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from connectors import run_connector
from connectors.base import ConnectorNotConfigured, NothingKept
from crm.query import answer, find_template, run_query
from errors import UpstreamError, describe

logger = logging.getLogger("clawrange.crm.api")

_PUBLIC_HEALTH_KEYS = ("status", "adapter", "leads")


class QueryPrompt(BaseModel):
    prompt: str


class TemplateRun(BaseModel):
    template: str
    params: dict = {}


_sync_locks: dict[str, threading.Lock] = {}
_sync_locks_guard = threading.Lock()


def _connector_lock(connector_id: str) -> threading.Lock:
    """One lock per connector so concurrent syncs can't double-run it."""
    with _sync_locks_guard:
        return _sync_locks.setdefault(connector_id, threading.Lock())


def create_crm_router(profile, crm, *, llm=None, http_client=None) -> APIRouter:
    """Build the CRM router bound to ``profile`` + ``crm`` adapter."""
    router = APIRouter(tags=["crm"])
    templates = profile.query_templates()

    def _answer_kwargs() -> dict:
        return {"llm": llm} if llm is not None else {}

    @router.get("/crm/templates")
    def list_templates():
        return {
            "templates": [
                {
                    "name": t.get("name"),
                    "description": t.get("description", ""),
                    "params": t.get("params", {}),
                }
                for t in templates
            ]
        }

    @router.get("/crm/leads")
    def list_leads(
        status: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=1000),
    ):
        filters = {"status": status} if status else None
        try:
            return {"rows": crm.list("leads", filters=filters, limit=limit)}
        except UpstreamError as exc:
            raise HTTPException(502, str(exc))

    @router.post("/crm/query")
    async def query_nl(body: QueryPrompt):
        try:
            return await answer(body.prompt, crm, templates, **_answer_kwargs())
        except NotImplementedError as exc:
            raise HTTPException(501, str(exc))

    @router.post("/crm/query/run")
    def query_run(body: TemplateRun):
        template = find_template(templates, body.template)
        if template is None:
            raise HTTPException(404, f"unknown template '{body.template}'")
        try:
            rows = run_query(crm, template, body.params)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except NotImplementedError as exc:
            raise HTTPException(501, str(exc))
        return {"rows": rows, "template": body.template, "params": body.params}

    @router.post("/crm/sync/{connector_id}")
    def sync_connector(connector_id: str):
        spec = profile.connector(connector_id)
        if spec is None:
            raise HTTPException(404, f"unknown connector '{connector_id}'")
        lock = _connector_lock(connector_id)
        if not lock.acquire(blocking=False):
            raise HTTPException(409, f"connector '{connector_id}' is already syncing")
        try:
            counts = run_connector(spec, crm, http_client=http_client)
        except ConnectorNotConfigured as exc:
            # The message names the missing setting, never its value.
            raise HTTPException(
                409, f"connector '{connector_id}' is not configured ({exc})"
            )
        except NothingKept as exc:
            raise HTTPException(502, f"connector '{connector_id}' {exc}")
        except Exception as exc:
            # Log the detail server-side only: httpx errors embed the full
            # URL, which can carry a credential in its query string.
            logger.warning("crm sync %s failed: %s", connector_id, describe(exc))
            raise HTTPException(
                502, f"connector '{connector_id}' sync failed; see server logs"
            )
        finally:
            lock.release()
        return counts

    @router.get("/healthz/crm")
    def healthz_crm():
        # Public route: report only whitelisted, non-sensitive keys (never
        # the DB path, REST base_url or a raw error string).
        health = crm.health()
        adapter = {k: health[k] for k in _PUBLIC_HEALTH_KEYS if k in health}
        body = {
            "configured": bool(profile.crm),
            "adapter": adapter,
            "connectors": [c.get("id") for c in profile.connectors],
            "templates": [t.get("name") for t in templates],
        }
        if adapter.get("status") == "error":
            return JSONResponse(body, status_code=503)
        return body

    return router
