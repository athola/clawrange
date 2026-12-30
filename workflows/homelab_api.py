"""Homelab HTTP API router.

A factory that builds ``/homelab/*`` and ``/healthz/homelab`` bound to a
tenant profile. ``app.py`` mounts it only when the active profile defines a
``homelab`` block, so other deployments expose none of these routes.

``/healthz/homelab`` is public (the dashboard polls it) and reports only
per-source ``configured``/``ok``/``last_success``/``failures``: never a URL,
and error text only for a caller with the bearer token.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, StrictBool, StrictInt, StrictStr

import auth
import http_body
import telegram
from homelab import security_service, service
from homelab.config import HomelabConfig, warn_incomplete
from homelab.findings import split_watched
from homelab.models import SOURCES, Observation, WatchConfig


def _summarize(obs: Observation, watch: WatchConfig) -> dict[str, Any]:
    sources: dict[str, Any] = {}
    for source in SOURCES:
        configured = source in obs.configured
        entry: dict[str, Any] = {
            "configured": configured,
            "ok": getattr(obs, source) is not None if configured else None,
        }
        if source in obs.errors:
            entry["error"] = obs.errors[source]
        sources[source] = entry
    counts: dict[str, int] = {}
    if obs.ha is not None:
        counts["entities"] = len(obs.ha)
        split = split_watched(obs.ha, watch.ignore_entities)
        counts["unavailable"] = len(split.unavailable)
        counts["unknown"] = len(split.unknown)
        counts["ignored"] = len(obs.ha) - len(split.watched)
    if obs.kuma is not None:
        counts["monitors"] = len(obs.kuma)
        counts["monitors_down"] = sum(1 for m in obs.kuma if m.status == 0)
    if obs.census is not None:
        counts["devices"] = len(obs.census.devices)
        counts["randomized_devices"] = sum(
            1 for d in obs.census.devices if d.randomized
        )
        if obs.census.kev is not None:
            counts["kev_entries"] = len(obs.census.kev)
    out: dict[str, Any] = {
        "when": obs.now.isoformat(),
        "sources": sources,
        "counts": counts,
    }
    parts = {k: v for k, v in obs.errors.items() if k.startswith("census.")}
    if parts:
        out["census_parts"] = parts
    return out


class SettingsChange(BaseModel):
    # Strict: lax mode would turn a JSON true into 1 before validation.
    kind: StrictStr
    op: StrictStr | None = None
    name: StrictStr | None = None
    value: StrictStr | StrictInt | None = None
    dry_run: StrictBool = True


class SettingsConfirm(BaseModel):
    code: StrictStr


def _add_settings_routes(router: APIRouter, config: Any) -> None:
    """Monitoring overrides: read, propose, confirm with the Telegram code.

    ``config`` is the ``Depends`` that yields the request's HomelabConfig.
    """

    @router.get("/homelab/settings")
    def settings(request: Request, cfg: HomelabConfig = config):
        return security_service.settings_view(request.app.state.brain_db, cfg)

    @router.post("/homelab/settings/propose")
    async def settings_propose(
        body: SettingsChange, request: Request, cfg: HomelabConfig = config
    ):
        raw = body.model_dump(exclude={"dry_run"}, exclude_none=True)
        try:
            return await security_service.propose(
                request.app.state.brain_db, cfg, raw, dry_run=body.dry_run
            )
        except security_service.Throttled as exc:
            raise HTTPException(429, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/homelab/settings/confirm")
    async def settings_confirm(
        body: SettingsConfirm, request: Request, cfg: HomelabConfig = config
    ):
        try:
            return await security_service.confirm(
                request.app.state.brain_db, cfg, body.code.strip()
            )
        except security_service.InvalidCode as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc


def _need_config(cfg: HomelabConfig) -> None:
    if not cfg.configured:
        raise HTTPException(status_code=409, detail="homelab is not configured")


def _add_mute_routes(router: APIRouter, config: Any) -> None:
    """Snooze and quiet mode (TR-031): they only keep the watch's own
    Telegram alerts quiet; nothing in Home Assistant or Kuma changes.

    ``config`` is the ``Depends`` that yields the request's HomelabConfig.
    """

    @router.get("/homelab/mutes")
    def mutes(request: Request):
        return service.mutes_view(request.app.state.brain_db)

    @router.post("/homelab/snooze")
    async def snooze(request: Request, cfg: HomelabConfig = config):
        _need_config(cfg)
        body = await http_body.json_object(request)
        try:
            return await service.snooze(
                request.app.state.brain_db,
                cfg,
                body.get("target"),
                body.get("minutes"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/homelab/quiet")
    async def quiet(request: Request, cfg: HomelabConfig = config):
        _need_config(cfg)
        body = await http_body.json_object(request)
        try:
            return await service.quiet(request.app.state.brain_db, body.get("minutes"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


def create_homelab_router(profile) -> APIRouter:
    """Build the homelab router bound to ``profile``'s ``homelab`` block."""
    router = APIRouter(tags=["homelab"])
    warn_incomplete(HomelabConfig.from_profile(profile))

    def current_config() -> HomelabConfig:
        """Built per request, as the watch and /home do, so an edit to
        ``local_file`` reaches every surface at once, with no restart."""
        return HomelabConfig.from_profile(profile)

    config = Depends(current_config)

    @router.get("/homelab/status")
    async def status(request: Request, cfg: HomelabConfig = config):
        if not cfg.configured:
            return {"status": "disabled"}
        eff = service.effective_config(request.app.state.brain_db, cfg)
        return _summarize(await service.live_observation(cfg), eff.watch)

    @router.get("/homelab/security")
    async def security_status(
        request: Request,
        cfg: HomelabConfig = config,
        new_days: int = Query(7, ge=1, le=90),
    ):
        if not cfg.configured:
            return {"status": "disabled"}
        return await security_service.status(
            request.app.state.brain_db, cfg, new_days=new_days
        )

    @router.get("/homelab/security/plan")
    async def security_plan(request: Request, cfg: HomelabConfig = config):
        if not cfg.configured:
            return {"status": "disabled"}
        return await security_service.plan(request.app.state.brain_db, cfg)

    _add_settings_routes(router, config)

    @router.post("/homelab/watch")
    async def watch_now(request: Request, cfg: HomelabConfig = config):
        with telegram.alert_source(service.WATCH_SOURCE):
            return await service.run_watch(
                request.app.state.brain_db, cfg, notify=telegram.notify
            )

    _add_mute_routes(router, config)

    @router.get("/healthz/homelab")
    def healthz_homelab(request: Request, cfg: HomelabConfig = config):
        return service.health(
            request.app.state.brain_db,
            cfg,
            detail=auth.is_authenticated(request),
        )

    return router
