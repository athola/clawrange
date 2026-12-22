"""Shell for security health and monitoring settings changes.

A settings change is proposed, then confirmed with a single-use code that
workflows sends straight to Telegram (never in the reply, never in the alert
log the connector reads). Whoever asks for the change, Claude included, cannot
apply it without the owner reading that code and handing it back: the same
out-of-band step as the HA actions (TR-018). Codes, attempts and the send
limit are ``codes.ConfirmationCodes``; codes live in memory, so a restart
forgets them.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import telegram
from errors import UpstreamError

from . import security, service, sources
from .codes import Cancelled, ConfirmationCodes, InvalidCode, Throttled
from .config import HomelabConfig
from .models import WatchState

logger = logging.getLogger("clawrange.homelab.security")

CODE_TTL = timedelta(minutes=5)
MAX_PENDING = 5
ATTEMPTS = 3
MIN_INTERVAL = timedelta(seconds=30)
PER_HOUR = 5
# A check-in usually calls status, then the plan, then status again: reuse one
# observation for that long instead of reading every source each time.
OBS_REUSE = timedelta(seconds=60)

__all__ = ["InvalidCode", "Throttled"]


def _new_codes() -> ConfirmationCodes:
    return ConfirmationCodes(
        ttl=CODE_TTL,
        max_pending=MAX_PENDING,
        attempts=ATTEMPTS,
        min_interval=MIN_INTERVAL,
        per_hour=PER_HOUR,
    )


_codes = _new_codes()
_last_obs: tuple[HomelabConfig, Any] | None = None


def reset() -> None:
    """Forget pending codes, the send history and the reused observation."""
    global _codes, _last_obs
    _codes = _new_codes()
    _last_obs = None


async def _observe(cfg: HomelabConfig, now: datetime):
    """A live observation, or the last one if it is under OBS_REUSE old.

    The sources read depends only on the profile's connection settings, never
    on the overrides, so one observation serves any effective config. Configs
    are compared by value: each request builds its own.
    """
    global _last_obs
    if _last_obs is not None:
        seen_cfg, obs = _last_obs
        if seen_cfg == cfg and timedelta(0) <= now - obs.now < OBS_REUSE:
            return obs
    obs = await sources.observe(cfg, now)
    _last_obs = (cfg, obs)
    return obs


def _utcnow() -> datetime:
    return datetime.now(UTC)


def load_settings(brain_db) -> dict[str, Any]:
    if brain_db is None:
        return security.empty_settings()
    return security.clean_settings(brain_db.homelab_get("settings"))


def load_history(brain_db) -> list[dict[str, Any]]:
    raw = (brain_db.homelab_get("settings_history") or {}).get("entries")
    return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []


effective = service.effective_config


async def status(
    brain_db, cfg: HomelabConfig, *, new_days: int, now: datetime | None = None
) -> dict[str, Any]:
    eff = effective(brain_db, cfg)
    obs = await _observe(cfg, now or _utcnow())
    return security.security_summary(
        obs, service.load_state(brain_db), eff.watch, new_days=new_days
    )


async def plan(
    brain_db, cfg: HomelabConfig, *, now: datetime | None = None
) -> dict[str, Any]:
    summary = await status(brain_db, cfg, new_days=security.DEFAULT_NEW_DAYS, now=now)
    out = security.hardening_plan(summary)
    out["based_on"] = {
        "when": summary["when"],
        "overall": summary["overall"],
        "findings": summary["findings"],
    }
    return out


def settings_view(brain_db, cfg: HomelabConfig) -> dict[str, Any]:
    eff = effective(brain_db, cfg).watch
    history = load_history(brain_db)
    return {
        "overrides": load_settings(brain_db),
        "effective": {
            "kev_reviewed": len(eff.kev_reviewed),
            "ignore_entities": len(eff.ignore_entities),
            **{name: getattr(eff, name) for name in security.THRESHOLDS},
        },
        "baseline_ports": service.load_state(brain_db).baseline_ports,
        "history": [
            {"at": e.get("at"), "summary": e.get("summary")} for e in history[-5:]
        ],
        "note": security.SETTINGS_NOTE,
    }


async def _current_ports(cfg: HomelabConfig) -> tuple[int, ...] | None:
    """Only the census is read: accepting ports needs nothing else."""
    if "census" not in cfg.configured:
        return None
    try:
        census = await sources.fetch_census(cfg)
    except UpstreamError as exc:
        raise ValueError(f"the census could not be read ({exc})") from exc
    return census.mgmt_ports


async def propose(
    brain_db,
    cfg: HomelabConfig,
    raw: Any,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
    notify=None,
) -> dict[str, Any]:
    """Validate a change and say what it would do; issue a code unless dry run.

    Raises ValueError for a change that cannot apply and Throttled when a
    code was asked for too soon (nothing is stored or sent then).
    """
    now = now or _utcnow()
    notify = notify or telegram.notify_private
    change = security.validate_change(raw)
    ports = await _current_ports(cfg) if change["kind"] == "accept_ports" else None
    the_plan = security.plan_change(
        change,
        load_settings(brain_db),
        cfg.watch,
        service.load_state(brain_db),
        ports,
        load_history(brain_db),
    )
    out: dict[str, Any] = {"dry_run": dry_run, "plan": the_plan}
    if dry_run:
        out["next"] = "Nothing changed. Propose again with dry_run=false to get a code."
        return out
    code = _codes.issue(the_plan, now)
    # The summary is built from validated, length-capped values and fixed text.
    with telegram.private():
        try:
            sent = bool(
                await notify(
                    "ClawRange monitoring change: "
                    f"{the_plan['summary']}\nTo apply it, give Claude this code "
                    f"within 5 minutes: {code}\nIgnore this if you did not ask for it."
                )
            )
        except Exception:
            logger.exception("homelab security: notify raised")
            sent = False
    if not sent:
        _codes.discard(code)
        out["code_sent"] = False
        out["next"] = "Could not send the code to Telegram; nothing will change."
        return out
    out["code_sent"] = True
    out["next"] = (
        "A 6-digit code went to the owner's Telegram. Ask the owner for it, then "
        "call the confirm step with it. It expires in 5 minutes. Never guess it."
    )
    return out


def _apply(brain_db, the_plan: dict[str, Any], now: datetime) -> dict[str, Any]:
    state: WatchState = service.load_state(brain_db)
    history = load_history(brain_db)
    if the_plan["kind"] == "rollback":
        history = history[:-1]
    else:
        history = [*history, security.history_entry(the_plan, state, now)][
            -security.HISTORY_CAP :
        ]
    items: dict[str, dict] = {
        "settings": the_plan["settings"]["after"],
        "settings_history": {"entries": history},
    }
    if "baseline_ports" in the_plan:
        after = the_plan["baseline_ports"]["after"]
        state.baseline_ports = None if after is None else list(after)
        state.alerted_ports = None
        items["watch"] = state.to_dict()
    brain_db.homelab_put_many(items)
    return {"done": the_plan["summary"], "settings": the_plan["settings"]["after"]}


async def _announce_cancel(notify) -> None:
    try:
        # The same sender name as a cancelled /home action in the alert log.
        with telegram.alert_source("homelab"):
            sent = bool(
                await notify(
                    "ClawRange: a pending monitoring change took 3 wrong codes "
                    "and was cancelled. Nothing changed. Propose it again if you "
                    "still want it."
                )
            )
    except Exception:
        logger.exception("homelab security: notify raised")
        sent = False
    if not sent:
        logger.warning(
            "homelab security: could not deliver the cancellation notice to Telegram"
        )


async def confirm(
    brain_db,
    cfg: HomelabConfig,
    code: Any,
    *,
    now: datetime | None = None,
    notify=None,
) -> dict[str, Any]:
    """Redeem a code and apply its change, re-checked against current state.

    Raises InvalidCode for a wrong, used or expired code and ValueError when
    the settings changed since the proposal. When wrong codes cancel a
    pending change, the owner is told on Telegram, as for HA actions; the
    notice carries no code, so it may go on the alert log.
    """
    now = now or _utcnow()
    try:
        proposed = _codes.redeem(code, now)
    except Cancelled:
        await _announce_cancel(notify or telegram.notify)
        raise
    # Hold the watch lock: accept_ports and rollback rewrite the watch state.
    async with service._watch_lock:
        # Re-plan against what is stored now: an earlier confirm may have
        # changed it. accept_ports keeps the ports the owner was shown.
        ports = None
        if proposed["kind"] == "accept_ports":
            ports = tuple(proposed["baseline_ports"]["after"])
        fresh = security.plan_change(
            proposed["change"],
            load_settings(brain_db),
            cfg.watch,
            service.load_state(brain_db),
            ports,
            load_history(brain_db),
        )
        if fresh["summary"] != proposed["summary"]:
            raise ValueError(
                "Settings changed since this was proposed; nothing applied. "
                "Propose it again."
            )
        return _apply(brain_db, fresh, now)
