"""Shell for security health and monitoring settings changes.

A settings change is proposed, then confirmed with a single-use code that
workflows sends straight to Telegram (never in the reply, never in the alert
log the connector reads). Whoever asks for the change, Claude included, cannot
apply it without the owner reading that code and handing it back: the same
out-of-band step as the HA actions (TR-018), with its own lockout.
"""

from __future__ import annotations

import logging
import secrets
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any

import telegram

from . import security, service, sources
from .config import HomelabConfig
from .models import WatchState

logger = logging.getLogger("clawrange.homelab.security")

CODE_TTL = timedelta(minutes=5)
MAX_PENDING = 5
LOCKOUT_FAILS = 3
LOCKOUT_WINDOW = timedelta(minutes=10)
LOCKOUT_FOR = timedelta(minutes=10)

_pending: OrderedDict[str, tuple[dict[str, Any], datetime]] = OrderedDict()
_bad: list[datetime] = []
_lockout_until: datetime | None = None


def reset() -> None:
    """Forget pending codes and lockout state (tests)."""
    global _lockout_until
    _pending.clear()
    _bad.clear()
    _lockout_until = None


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
    obs = await sources.observe(eff, now or _utcnow())
    return security.security_summary(
        obs, service.load_state(brain_db), eff.watch, new_days=new_days
    )


async def plan(brain_db, cfg: HomelabConfig) -> dict[str, Any]:
    summary = await status(brain_db, cfg, new_days=security.DEFAULT_NEW_DAYS)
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
        "note": "Overrides only add to the profile and its local_file; they "
        "never remove what those set.",
    }


async def _current_ports(cfg: HomelabConfig) -> tuple[int, ...] | None:
    if "census" not in cfg.configured:
        return None
    obs = await sources.observe(cfg, _utcnow())
    return obs.census.mgmt_ports if obs.census is not None else None


async def propose(
    brain_db,
    cfg: HomelabConfig,
    raw: Any,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
    notify=None,
) -> dict[str, Any]:
    """Validate a change and say what it would do; issue a code unless dry run."""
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
    for code in [c for c, (_, exp) in _pending.items() if exp < now]:
        del _pending[code]
    code = f"{secrets.randbelow(1_000_000):06d}"
    while code in _pending:
        code = f"{secrets.randbelow(1_000_000):06d}"
    _pending[code] = (the_plan, now + CODE_TTL)
    while len(_pending) > MAX_PENDING:
        _pending.popitem(last=False)
    # The summary is built from validated values and fixed text only.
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
        _pending.pop(code, None)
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


async def confirm(
    brain_db,
    cfg: HomelabConfig,
    code: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Redeem a code and apply its change, re-checked against current state."""
    global _lockout_until
    now = now or _utcnow()
    if _lockout_until is not None:
        if now < _lockout_until:
            raise PermissionError(
                "Confirmations are off for a few minutes after repeated bad codes."
            )
        _lockout_until = None
    for c in [c for c, (_, exp) in _pending.items() if exp < now]:
        del _pending[c]
    entry = _pending.pop(code, None) if isinstance(code, str) else None
    if entry is None:
        _bad[:] = [t for t in _bad if now - t < LOCKOUT_WINDOW]
        _bad.append(now)
        if len(_bad) >= LOCKOUT_FAILS:
            _bad.clear()
            _lockout_until = now + LOCKOUT_FOR
            raise PermissionError(
                "Invalid code. Too many bad codes: "
                "confirmations are off for 10 minutes."
            )
        raise PermissionError("Invalid or expired code.")
    _bad.clear()
    proposed = entry[0]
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
