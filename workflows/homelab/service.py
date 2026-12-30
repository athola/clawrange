"""Imperative shell: run the watch, keep its state and health, gate actions.

State lives in the brain database's ``homelab_state`` table, never in brain
pages. Nothing here is ever sent to an LLM: alerts, reports and replies are
rendered by deterministic code from sanitized strings.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import connectivity
import telegram
import tenant_profile
from clock import local_label, local_time, utcnow
from errors import REQUEST_FAILED, TIMED_OUT, UpstreamError

from . import HOMELAB_REPLY_MARKER, actions, findings, security, sources, todo
from .actions import authorize
from .codes import Cancelled, InvalidCode, Throttled
from .config import HomelabConfig
from .models import SOURCES, Observation, WatchState, is_int, ports_damaged
from .parse import as_dict, parse_time, safe_label
from .report import render_net

logger = logging.getLogger("clawrange.homelab")

Notify = Callable[[str], Awaitable[bool]]

MESSAGE_CAP = 3500
OUTBOX_CAP = 20
ERROR_CAP = 120
# The watch runs every 5 minutes; three missed passes means it has stopped.
HEALTH_STALE_AFTER = timedelta(minutes=15)
# "dropped" is how notes stored before the catch-up listed them read.
DROPPED_RE = re.compile(r"^(\d+) older homelab alerts (?:left out|dropped)")
# The watch signs its alerts with this name whatever its schedule is called,
# so the catch-up can tell that they are resent from the outbox.
WATCH_SOURCE = "homelab_watch"
# Alerts that fell out of the outbox: never resent, so the catch-up lists them.
OVERFLOW_SOURCE = "homelab_overflow"
STATE_UNREADABLE_ALERT = "homelab watch state was unreadable; relearning baselines"
OUTBOX_UNREADABLE_ALERT = (
    "homelab outbox was unreadable; alerts waiting to be sent may be lost"
)

SETTINGS_UNREADABLE_ALERT = (
    "your confirmed monitoring changes were unreadable and are not in use; the "
    "profile's own settings apply until you make the changes again"
)

_watch_lock = asyncio.Lock()
_pending = actions.new_codes()


def _short(text: str) -> str:
    """A one-line, length-capped error reason for storage and display."""
    return " ".join(str(text).split())[:ERROR_CAP]


# Leads each message that holds a code: the alert log never sees those, so only
# this tells the chat proxy that a quote of one is private. The backslash
# keeps Telegram's Markdown from dropping the brackets.
CODE_MARKER = f"\\{HOMELAB_REPLY_MARKER} "


async def _send(notify: Notify, text: str) -> bool:
    try:
        return bool(await notify(text))
    except Exception:
        # Local container logs only: the message (which may hold a code) is
        # never part of the log record, and the traceback carries no token.
        logger.exception("homelab: notify raised")
        return False


async def announce_cancel(notify: Notify, text: str) -> None:
    """Tell the owner wrong codes cancelled a request, for HA actions and
    settings alike. The text carries no code, so it goes on the alert log."""
    with telegram.alert_source("homelab"):
        sent = await _send(notify, text)
    if not sent:
        logger.warning("homelab: could not deliver the cancellation notice to Telegram")


# ─── State ──────────────────────────────────────────────────────────


def effective_config(brain_db, cfg: HomelabConfig) -> HomelabConfig:
    """``cfg`` with the monitoring overrides stored under ``settings``.

    Overrides only add to the profile's lists or move a threshold inside
    fixed bounds (``security.apply_overrides``); they change through a
    confirmed proposal only (``security_service``).
    """
    if brain_db is None:
        return cfg
    stored = brain_db.homelab_get("settings")
    if not stored:
        return cfg
    return replace(cfg, watch=security.apply_overrides(cfg.watch, stored))


def load_state(brain_db) -> WatchState:
    return WatchState.from_dict(brain_db.homelab_get("watch"))


def _load_state_checked(brain_db) -> tuple[WatchState, bool]:
    """The watch state, and whether a stored row was there but unreadable.

    A damaged port baseline counts: dropped on its own, the ports open now
    would become the baseline without a word.
    """
    value, unreadable = brain_db.homelab_load("watch")
    if unreadable or ports_damaged(as_dict(value).get("baseline_ports")):
        logger.error(
            "homelab: stored watch state is unreadable (not a JSON object, or "
            "a damaged port baseline); relearning baselines"
        )
        return WatchState(), True
    return WatchState.from_dict(value), False


def _settings_alert(brain_db) -> str | None:
    """What to tell the owner when the stored overrides became unreadable.

    Once, not on every pass: the health record remembers it. The damaged row
    stays as it is until the next confirmed change replaces it.
    """
    if not brain_db.homelab_load("settings")[1]:
        return None
    if as_dict(brain_db.homelab_get("health")).get("settings_unreadable"):
        return None
    logger.error("homelab: stored monitoring settings are unreadable; not in use")
    return SETTINGS_UNREADABLE_ALERT


async def live_observation(cfg: HomelabConfig, now: datetime | None = None):
    return await sources.observe(cfg, now or utcnow())


def _health_record(
    brain_db, cfg: HomelabConfig, obs: Observation, state: WatchState, now: datetime
) -> dict[str, Any]:
    stored = brain_db.homelab_get("health") or {}
    previous = as_dict(stored.get("sources"))
    record: dict[str, Any] = {}
    for source in SOURCES:
        if source not in cfg.configured:
            continue
        old = as_dict(previous.get(source))
        ok = getattr(obs, source) is not None
        record[source] = {
            "ok": ok,
            "last_success": now.isoformat() if ok else old.get("last_success"),
            "failures": state.failures.get(source, 0),
            "last_error": "" if ok else _short(obs.errors.get(source, "")),
        }
    parts = {
        key.removeprefix("census."): _short(reason)
        for key, reason in obs.errors.items()
        if key.startswith("census.")
    }
    census_when = stored.get("census_when")
    if obs.census is not None:
        census_when = obs.census.when.isoformat()
    return {
        "sources": record,
        "last_run": now.isoformat(),
        "census_when": census_when,
        "census_parts": parts if obs.census is not None else stored.get("census_parts"),
        "settings_unreadable": brain_db.homelab_load("settings")[1],
    }


def _compose(lines: list[str]) -> tuple[str, list[str]]:
    """One message of alert lines, capped; the lines that did not fit."""
    header = f"Homelab: {len(lines)} alert(s)"
    shown: list[str] = []
    # In Telegram's units: a message over its limit would block the outbox.
    size = telegram.text_units(header) + 40  # room for the overflow note
    for line in lines:
        size += telegram.text_units(line) + 3
        if shown and size > MESSAGE_CAP:
            break
        shown.append(line[:MESSAGE_CAP])
    rest = lines[len(shown) :]
    text = header + "\n" + "\n".join(f"- {line}" for line in shown)
    if rest:
        text += f"\n({len(rest)} more follow)"
    return text, rest


def _cap_outbox(lines: list[str]) -> tuple[list[str], int, list[str]]:
    """Keep the newest lines; summarise what fell off as one synthetic line.

    Also returns how many alerts that line stands for, and the ones that
    fell off just now.
    """
    if len(lines) <= OUTBOX_CAP:
        return lines, 0, []
    keep = lines[-(OUTBOX_CAP - 1) :]
    dropped = 0
    fell_off = []
    for line in lines[: len(lines) - len(keep)]:
        if m := DROPPED_RE.match(line):
            dropped += int(m.group(1))
        else:
            dropped += 1
            fell_off.append(line)
    note = (
        f"{dropped} older homelab alerts left out here; a catch-up message lists them"
    )
    return [note, *keep], dropped, fell_off


def _outbox_lines(brain_db) -> list[str]:
    """The lines still to be sent; an unreadable row becomes one that says so."""
    value, unreadable = brain_db.homelab_load("outbox")
    if unreadable or not isinstance(as_dict(value).get("lines", []), list):
        logger.error("homelab: stored outbox is unreadable; starting it empty")
        return [OUTBOX_UNREADABLE_ALERT]
    return [str(x) for x in as_dict(value).get("lines", [])]


async def _deliver(
    brain_db, lines: list[str], notify: Notify
) -> tuple[bool | None, int]:
    """Send one message of stored ``lines``: (delivered, alerts left out).

    What was not sent stays in the outbox, capped only when Telegram did not
    take the message: its first lines are the most urgent ones of the pass.
    """
    if not lines:
        return None, 0
    text, rest = _compose(lines)
    if await _send(notify, text):
        brain_db.homelab_put("outbox", {"lines": rest})
        return True, 0
    kept, dropped, fell_off = _cap_outbox(lines)
    if dropped:
        logger.warning("homelab: outbox full, dropped %d older alert(s)", dropped)
        # Before the outbox forgets them: a crash in between repeats an alert
        # rather than losing it.
        for line in fell_off:
            brain_db.record_alert(OVERFLOW_SOURCE, line, False)
        brain_db.homelab_put("outbox", {"lines": kept})
    return False, dropped


OFFLINE_KEY = "offline"


def _parse_offline(value: Any) -> findings.Offline | None:
    raw = as_dict(value)
    since = parse_time(raw.get("since"))
    if since is None:
        return None
    checks = raw.get("checks")
    return findings.Offline(
        since,
        max(1, checks) if is_int(checks) else 1,
        parse_time(raw.get("ended")),
    )


def _load_offline(brain_db) -> tuple[findings.Offline | None, list[findings.Offline]]:
    """The open offline stretch, and finished ones quiet mode is holding."""
    raw = as_dict(brain_db.homelab_get(OFFLINE_KEY))
    stored = raw.get("held")
    held = [
        off
        for off in map(_parse_offline, stored if isinstance(stored, list) else [])
        if off and off.ended
    ]
    current = _parse_offline(raw)
    if current and current.ended:
        # Rows written before ``held`` existed kept a finished stretch here.
        return None, [current, *held]
    return current, held


def _offline_fields(off: findings.Offline) -> dict[str, Any]:
    return {
        "since": off.since.isoformat(),
        "checks": off.checks,
        "ended": off.ended.isoformat() if off.ended else None,
    }


def _offline_row(
    current: findings.Offline | None, held: list[findings.Offline]
) -> dict[str, Any]:
    row = _offline_fields(current) if current else {}
    if held:
        row["held"] = [_offline_fields(off) for off in held]
    return row


def _offline_text(off: findings.Offline, cfg: HomelabConfig) -> str:
    tz = tenant_profile.operator_timezone(fallback="UTC")
    names = " and ".join(
        findings.SOURCE_LABELS[s]
        for s in SOURCES
        if s in findings.NETWORK_SOURCES and s in cfg.configured
    )
    ended = off.ended or off.since
    same_day = ended - off.since < timedelta(hours=12)
    until = local_time(ended, tz) if same_day else local_label(ended, tz)
    return (
        f"This machine was offline from about {local_label(off.since, tz)} to "
        f"{until}. {names} checks that got no answer then are not counted."
    )


async def _still_online(was_offline: findings.Offline | None, obs: Observation) -> bool:
    """Whether this machine has internet. Probed only when it matters: a
    source did not answer, or an offline stretch is still open."""
    if was_offline or findings.unanswered(obs):
        return await connectivity.online()
    return True


async def run_watch(
    brain_db,
    cfg: HomelabConfig,
    *,
    now: datetime | None = None,
    notify: Notify = telegram.notify,
) -> dict[str, Any]:
    """One watch pass: observe, evaluate, persist, then alert.

    The new state, the health record and the outbox (old lines plus this
    pass's alerts) are stored in one transaction before anything is sent, so
    a crash or a failed send loses nothing; lines are removed from the outbox
    only after Telegram accepted them.
    """
    if not cfg.configured:
        return {"status": "disabled"}
    async with _watch_lock:
        cfg = effective_config(brain_db, cfg)
        now = now or utcnow()
        state, unreadable = _load_state_checked(brain_db)
        obs = await sources.observe(cfg, now)
        muted = active_mutes(brain_db, now)
        quiet = findings.MUTE_ALL in muted
        was_offline, held = _load_offline(brain_db)
        online = await _still_online(was_offline, obs)
        offline, over = findings.track_offline(
            was_offline,
            online,
            now,
            cfg.watch.source_down_after,
        )
        if over:
            held.append(over)
        new_state, alerts = findings.evaluate(
            state, obs, cfg.watch, muted, offline=not online
        )
        texts = [a.text for a in alerts]
        suppressed = 0
        if quiet:
            # Quiet mode: nothing goes out. Entities and monitors still down
            # when it ends alert then (see findings.evaluate), and so do
            # finished offline stretches.
            suppressed, texts = len(texts), []
        else:
            texts = [_offline_text(off, cfg) for off in held] + texts
            held = []
        if settings_alert := _settings_alert(brain_db):
            texts.insert(0, settings_alert)
        if unreadable:
            texts.insert(0, STATE_UNREADABLE_ALERT)
        queued = _outbox_lines(brain_db)
        lines = queued + texts
        brain_db.homelab_put_many(
            {
                "watch": new_state.to_dict(),
                "health": _health_record(brain_db, cfg, obs, new_state, now),
                "outbox": {"lines": lines},
                OFFLINE_KEY: _offline_row(offline, held),
            }
        )
        delivered, dropped = await _deliver(brain_db, lines, notify)
    return {
        "status": "ok",
        "alerts": len(texts),
        "queued": len(queued),
        "delivered": delivered,
        "dropped": dropped,
        "suppressed": suppressed,
        "errors": dict(obs.errors),
        "offline": not online,
    }


# ─── Snooze and quiet mode (TR-031) ─────────────────────────────────

MUTES_KEY = "mutes"
SNOOZE_MAX_MINUTES = 7 * 24 * 60
SNOOZE_MAX_TARGETS = 20
QUIET_MAX_MINUTES = 4 * 60
TARGET_MAX_CHARS = 200
_ENTITY_RE = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+", re.ASCII)
# Mutes are one row that run_watch only reads, so they need no watch pass
# to finish first: their own lock keeps two writers apart.
_mutes_lock = asyncio.Lock()


def _stored_mutes(brain_db, now: datetime) -> dict[str, Any]:
    """The live mutes: ``targets`` (mute key -> {until, label}),
    ``quiet_until``, and when the current or last quiet stretch began and
    ended (``quiet_since``, ``quiet_ended``). Expired and malformed entries
    are dropped."""
    raw = as_dict(brain_db.homelab_get(MUTES_KEY))
    targets: dict[str, dict[str, str]] = {}
    for key, entry in as_dict(raw.get("targets")).items():
        entry = as_dict(entry)
        until = parse_time(entry.get("until"))
        if until is not None and until > now:
            targets[str(key)] = {
                "until": until.isoformat(),
                "label": str(entry.get("label") or key),
            }
    quiet = parse_time(raw.get("quiet_until"))
    since = parse_time(raw.get("quiet_since"))
    ended = parse_time(raw.get("quiet_ended")) or quiet
    on = quiet is not None and quiet > now
    return {
        "targets": targets,
        "quiet_until": quiet.isoformat() if on and quiet else None,
        "quiet_since": (since or now).isoformat() if on or since else None,
        "quiet_ended": ended.isoformat() if ended and not on else None,
    }


def _quiet_start(brain_db, mutes: dict[str, Any], now: datetime) -> datetime:
    """When the four hours of a quiet stretch asked for now began.

    Ending quiet mode and asking again goes on with the same stretch until a
    watch pass ran in between: only a pass sends the alerts quiet mode held
    back. A watch that stopped must not refuse quiet mode for ever.
    """
    since = parse_time(mutes["quiet_since"])
    ended = parse_time(mutes["quiet_ended"])
    if since is None:
        return now
    if mutes["quiet_until"]:
        return since
    last_run = parse_time(as_dict(brain_db.homelab_get("health")).get("last_run"))
    if (
        ended is None
        or (last_run is not None and last_run > ended)
        or now - ended > HEALTH_STALE_AFTER
    ):
        return now
    return since


def active_mutes(brain_db, now: datetime) -> frozenset[str]:
    """What ``findings.evaluate`` should keep quiet on this pass."""
    mutes = _stored_mutes(brain_db, now)
    keys = set(mutes["targets"])
    if mutes["quiet_until"]:
        keys.add(findings.MUTE_ALL)
    return frozenset(keys)


def mutes_view(brain_db, now: datetime | None = None) -> dict[str, Any]:
    now = now or utcnow()
    mutes = _stored_mutes(brain_db, now)
    return {
        "quiet_until": mutes["quiet_until"],
        "snoozed": [
            {"target": v["label"], "key": k, "until": v["until"]}
            for k, v in sorted(mutes["targets"].items(), key=lambda kv: kv[1]["until"])
        ],
    }


async def _ha_entity(cfg: HomelabConfig, brain_db, entity_id: str) -> str:
    """The mute key for an entity Home Assistant really has.

    A typo must not look snoozed while the real entity keeps alerting. When
    Home Assistant cannot be read, only an entity the watch already holds as
    unavailable is accepted: those are the ones that can alert.
    """
    if "ha" not in cfg.configured:
        raise ValueError("Home Assistant is not configured.")
    try:
        known = {e.entity_id for e in await sources.fetch_ha_states(cfg)}
    except UpstreamError as exc:
        if entity_id not in load_state(brain_db).ha_unavailable_since:
            raise ValueError(
                f"Could not read Home Assistant ({safe_label(str(exc), 60)}), and "
                f"{safe_label(entity_id)} is not one the watch holds as unavailable."
            ) from exc
        return findings.mute_key("ha", entity_id)
    if entity_id not in known:
        raise ValueError(f"Home Assistant has no entity {safe_label(entity_id)}.")
    return findings.mute_key("ha", entity_id)


async def _kuma_monitor(
    cfg: HomelabConfig, brain_db, text: str, *, required: bool
) -> tuple[str, str] | None:
    """(mute key, label) for a Kuma monitor named or numbered ``text``.

    None when nothing matches and ``required`` is false. While Kuma cannot
    be read, a monitor id the watch has seen still resolves.
    """
    if "kuma" not in cfg.configured:
        if required:
            raise ValueError("Uptime Kuma is not configured.")
        return None
    try:
        monitors = await sources.fetch_kuma(cfg)
    except UpstreamError as exc:
        if text in load_state(brain_db).kuma_status:
            return findings.mute_key("kuma", text), f"monitor {safe_label(text)}"
        if not required:
            return None
        reason = safe_label(str(exc), 60)
        raise ValueError(f"Could not read Uptime Kuma ({reason}); use an id.") from exc
    folded = text.casefold()
    hits = [m for m in monitors if m.id == text or m.name.casefold() == folded]
    if len(hits) > 1:
        raise ValueError(f"More than one Kuma monitor matches {safe_label(text)}.")
    if hits:
        return findings.mute_key("kuma", hits[0].id), safe_label(hits[0].name)
    if required:
        raise ValueError(f"Uptime Kuma has no monitor {safe_label(text)}.")
    return None


async def _resolve_target(cfg: HomelabConfig, brain_db, target: str) -> tuple[str, str]:
    """(mute key, label) for ``ha:<entity>``, ``kuma:<name or id>``, or a
    bare Kuma monitor name or HA entity id, Kuma names first (a monitor may
    be named like ``nas.local``). Raises ValueError with a reply-ready reason.
    """
    text = target.strip()
    kind, sep, rest = text.partition(":")
    if sep and kind.lower() == "ha":
        entity = rest.strip().lower()
        return await _ha_entity(cfg, brain_db, entity), entity
    if sep and kind.lower() == "kuma":
        hit = await _kuma_monitor(cfg, brain_db, rest.strip(), required=True)
        assert hit is not None
        return hit
    looks_ha = bool(_ENTITY_RE.fullmatch(text.lower()))
    hit = await _kuma_monitor(cfg, brain_db, text, required=not looks_ha)
    if hit is not None:
        return hit
    return await _ha_entity(cfg, brain_db, text.lower()), text.lower()


def _snoozed_target(mutes: dict[str, Any], target: str) -> tuple[str, str] | None:
    """(mute key, label) of the one live snooze ``target`` names, else None.

    Ending a snooze must not need its source: it may be down, or the entity
    or monitor may be gone.
    """
    text = target.strip()
    kind, sep, rest = text.partition(":")
    source, name = "", text
    if sep and kind.lower() in ("ha", "kuma"):
        source, name = kind.lower(), rest.strip()
    keys = {findings.mute_key("kuma", name), findings.mute_key("ha", name.lower())}
    labels = {name.casefold(), safe_label(name).casefold()}
    hits = [
        (key, entry["label"])
        for key, entry in mutes["targets"].items()
        if key.startswith(f"{source}:" if source else "")
        and (key in keys or entry["label"].casefold() in labels)
    ]
    return hits[0] if len(hits) == 1 else None


def _check_minutes(minutes: Any, most: int) -> int:
    if not isinstance(minutes, int) or isinstance(minutes, bool):
        raise ValueError("minutes must be a whole number")
    if not 0 <= minutes <= most:
        raise ValueError(f"minutes must be between 0 and {most}")
    return minutes


async def snooze(
    brain_db,
    cfg: HomelabConfig,
    target: Any,
    minutes: Any,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Keep one entity's or monitor's watch alerts quiet for ``minutes``;
    0 ends the snooze. Both come from a request body unchecked, so they
    are checked here. Raises ValueError with the reason."""
    now = now or utcnow()
    minutes = _check_minutes(minutes, SNOOZE_MAX_MINUTES)
    if not isinstance(target, str) or not target.strip():
        raise ValueError("target must be an entity id or a monitor name")
    if len(target) > TARGET_MAX_CHARS:
        raise ValueError(f"target is longer than {TARGET_MAX_CHARS} characters")
    ending = None
    if not minutes:
        ending = _snoozed_target(_stored_mutes(brain_db, now), target)
    key, label = ending or await _resolve_target(cfg, brain_db, target)
    async with _mutes_lock:
        mutes = _stored_mutes(brain_db, now)
        if minutes:
            full = len(mutes["targets"]) >= SNOOZE_MAX_TARGETS
            if key not in mutes["targets"] and full:
                raise ValueError(f"{SNOOZE_MAX_TARGETS} snoozes already; end one.")
            until = now + timedelta(minutes=minutes)
            mutes["targets"][key] = {"until": until.isoformat(), "label": label}
        else:
            mutes["targets"].pop(key, None)
        brain_db.homelab_put(MUTES_KEY, mutes)
    until_iso = mutes["targets"].get(key, {}).get("until")
    return {"target": label, "key": key, "until": until_iso}


async def quiet(brain_db, minutes: Any, now: datetime | None = None) -> dict[str, Any]:
    """Quiet mode: no new watch alerts for ``minutes`` (a reboot); 0 ends
    it. It may be extended, but never past QUIET_MAX_MINUTES from when it
    started, so a repeated request cannot keep the watch silent
    (``_quiet_start``)."""
    now = now or utcnow()
    minutes = _check_minutes(minutes, QUIET_MAX_MINUTES)
    async with _mutes_lock:
        mutes = _stored_mutes(brain_db, now)
        if not minutes:
            if mutes["quiet_until"]:
                mutes["quiet_ended"] = now.isoformat()
            mutes["quiet_until"] = None
        else:
            since = _quiet_start(brain_db, mutes, now)
            until = now + timedelta(minutes=minutes)
            limit = since + timedelta(minutes=QUIET_MAX_MINUTES)
            if until > limit:
                raise ValueError(
                    f"Quiet mode can last {QUIET_MAX_MINUTES} minutes from when "
                    f"it started ({since.isoformat()}). A new one can start "
                    "after the next watch pass with quiet mode off (every 5 "
                    "minutes)."
                )
            mutes["quiet_until"] = until.isoformat()
            mutes["quiet_since"] = since.isoformat()
            mutes["quiet_ended"] = None
        brain_db.homelab_put(MUTES_KEY, mutes)
    return {"quiet_until": mutes["quiet_until"]}


# ─── Health ─────────────────────────────────────────────────────────


def _age_exceeds(value: Any, now: datetime, limit: timedelta) -> bool:
    """True when ``value`` (an ISO time) is older than ``limit``.

    None (nothing recorded yet) is not old; anything unreadable is.
    """
    if value is None:
        return False
    then = parse_time(value)
    return then is None or now - then > limit


def health(
    brain_db,
    cfg: HomelabConfig,
    *,
    detail: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Per-source health; never URLs or the token, error text only on detail.

    ``degraded`` also covers a watch that stopped running (no pass for
    three intervals), a census file that has gone stale and a machine with
    no internet (``offline``), which cannot tell how its sources are doing.
    """
    now = now or utcnow()
    cfg = effective_config(brain_db, cfg)
    rec = brain_db.homelab_get("health") or {}
    recorded = as_dict(rec.get("sources"))
    out: dict[str, Any] = {}
    problems: list[str] = []
    for source in SOURCES:
        configured = source in cfg.configured
        entry = as_dict(recorded.get(source))
        ok = bool(entry.get("ok")) if configured else None
        failures = entry.get("failures")
        item: dict[str, Any] = {
            "configured": configured,
            "ok": ok,
            "last_success": entry.get("last_success") if configured else None,
            "failures": failures if configured and is_int(failures) else 0,
        }
        if source in cfg.incomplete:
            item["incomplete"] = True
            problems.append(f"{source}_incomplete")
        if detail and configured:
            item["error"] = _short(entry.get("last_error") or "")
        if source == "ha" and cfg.local_error:
            problems.append("ha_local_file")
            if detail:
                item["local_error"] = cfg.local_error
        if configured and (not ok or item["last_success"] is None):
            problems.append(source)
        out[source] = item
    if cfg.configured:
        if _load_offline(brain_db)[0]:
            problems.append("offline")
        if brain_db.homelab_load("settings")[1]:
            problems.append("settings_unreadable")
        last_run = rec.get("last_run")
        if _age_exceeds(last_run, now, HEALTH_STALE_AFTER):
            problems.append("watch_stalled")
        if "census" in cfg.configured and _age_exceeds(
            rec.get("census_when"),
            now,
            timedelta(hours=cfg.watch.census_max_age_hours),
        ):
            problems.append("census_stale")
        parts = as_dict(rec.get("census_parts"))
        if "census" in cfg.configured and parts:
            problems.append("census_parts")
            if detail:
                out["census"]["part_errors"] = {
                    str(k): _short(v) for k, v in parts.items()
                }
    if not cfg.configured and not cfg.incomplete and not problems:
        status = "disabled"
    else:
        status = "degraded" if problems else "ok"
    return {
        "status": status,
        "sources": out,
        "last_run": rec.get("last_run"),
        "census_when": rec.get("census_when") if "census" in cfg.configured else None,
        "problems": problems,
    }


# ─── Chat text ──────────────────────────────────────────────────────


def render_net_full(
    obs: Observation,
    state: WatchState,
    kev_reviewed: frozenset[str] = frozenset(),
) -> str:
    """`!net`: the census view plus Kuma monitors and per-source outages."""
    lines = [render_net(obs, state, kev_reviewed)]
    for source in SOURCES:
        if source in obs.configured and getattr(obs, source) is None:
            detail = safe_label(obs.errors.get(source, ""), 80) or "no detail"
            lines.append(f"OUTAGE {findings.SOURCE_LABELS[source]}: {detail}")
    if obs.kuma:
        names = {1: "up", 0: "down", 2: "pending", 3: "maintenance"}
        lines.append("Kuma monitors:")
        for m in sorted(obs.kuma, key=lambda m: m.name.lower())[:30]:
            state_text = (
                names.get(m.status, "no data") if m.status is not None else "no data"
            )
            uptime = (
                f" {m.uptime_24h * 100:.1f}% 24h" if m.uptime_24h is not None else ""
            )
            lines.append(f"{safe_label(m.name)}: {state_text}{uptime}")
        if len(obs.kuma) > 30:
            lines.append(f"...and {len(obs.kuma) - 30} more")
    return "\n".join(lines)


# ─── Actions ────────────────────────────────────────────────────────


async def request_action(
    cfg: HomelabConfig,
    service: str,
    entity_id: str,
    now: datetime,
    notify: Notify = telegram.notify_private,
) -> str:
    """Start a confirmed action. The code goes to Telegram, never the reply,
    and never the alert log the connector reads (TR-018, TR-030)."""
    if "ha" not in cfg.configured:
        return "Home Assistant is not configured."
    reason = authorize(cfg.rules, service, entity_id)
    if reason:
        return f"Denied: {reason}."
    # Only issue a code for an entity Home Assistant really has: a typo in an
    # allow-listed pattern ("light.*") must not produce a code for nothing.
    try:
        known = {e.entity_id for e in await sources.fetch_ha_states(cfg)}
    except UpstreamError as exc:
        return (
            "Could not read Home Assistant to check the entity "
            f"({safe_label(str(exc), 60)}); nothing was run."
        )
    if entity_id not in known:
        return f"Denied: Home Assistant has no entity {safe_label(entity_id)}."
    evicted = _pending.evicted
    try:
        code = _pending.issue((service, entity_id), now)
    except Throttled as exc:
        return f"{exc} Nothing was run."
    if _pending.evicted > evicted:
        # The operator's still-valid code stops working; say so in the log.
        actions.logger.warning(
            "homelab: dropped the oldest unredeemed confirmation code "
            "(more than %d pending)",
            actions.MAX_PENDING,
        )
    # service and entity_id passed authorize, so they are [a-z0-9_.] only:
    # nothing attacker-chosen reaches the message. private() holds whatever
    # notifier the caller passed: a code anyone could read in the alert log
    # would make the Telegram round trip pointless.
    with telegram.private():
        sent = await _send(
            notify,
            f"{CODE_MARKER}Confirm `{service}` on `{entity_id}`: "
            f"reply `/home confirm {code}` within 2 minutes.",
        )
    if not sent:
        _pending.discard(code)
        return "Could not send the confirmation code to Telegram; nothing was run."
    return (
        f"Confirmation code sent to Telegram separately for {safe_label(service)} "
        f"on {safe_label(entity_id)}. It expires in 2 minutes."
    )


def _may_have_run(exc: UpstreamError) -> bool:
    """The request may have reached Home Assistant though no answer came back.

    A refused connection never carried it, and an HTTP status is an answer,
    except from a proxy in front that says Home Assistant gave it none.
    """
    return str(exc).startswith((TIMED_OUT, REQUEST_FAILED, "HTTP 502", "HTTP 504"))


async def confirm_action(
    cfg: HomelabConfig,
    code: str,
    now: datetime,
    notify: Notify = telegram.notify,
) -> str:
    """Redeem a code and run the action, after re-checking the policy.

    A wrong code counts against every action pending now; one that takes
    three is cancelled and the owner is told on Telegram. With nothing
    pending a wrong code counts for nothing (TR-032 changed TR-018's global
    lockout, which any caller could trip).
    """
    try:
        redeemed = _pending.redeem(code, now)
    except Cancelled as exc:
        await announce_cancel(
            notify,
            f"Homelab: {exc.sentence('`/home` action')}. "
            "Ask again if you still want it.",
        )
        return str(exc)
    except InvalidCode as exc:
        return str(exc)
    service, entity_id = redeemed
    # The profile may have changed between request and confirmation.
    reason = authorize(cfg.rules, service, entity_id)
    if reason:
        return f"Denied: {reason}."
    if "ha" not in cfg.configured:
        return "Home Assistant is not configured."
    domain, _, name = service.partition(".")
    try:
        await sources.call_ha_service(cfg, domain, name, entity_id)
    except UpstreamError as exc:
        reason = safe_label(str(exc), 80)
        if _may_have_run(exc):
            return (
                f"No answer from Home Assistant ({reason}): it may or may not have "
                f"run. Check {safe_label(entity_id)} before you ask again."
            )
        return f"Home Assistant call failed: {reason}."
    return f"Done: {safe_label(service)} on {safe_label(entity_id)}."


# ─── /todo and /shop ────────────────────────────────────────────────

TODO_NOT_CONFIGURED = (
    "To-do lists are not configured (todo_lists in the homelab local_file)."
)


async def add_todo(cfg: HomelabConfig, word: str, text: str) -> str:
    """Add one chat message's item(s) to the list named by ``word``."""
    lists = dict(cfg.todo_lists)
    if "ha" not in cfg.configured or word not in lists:
        return TODO_NOT_CONFIGURED
    label = todo.LIST_LABELS[word]
    raw_items, skipped = todo.split_items(word, text)
    cleaned = [todo.clean_item(raw) for raw in raw_items]
    items = [item for item in cleaned if item is not None]
    if skipped and not cleaned:
        return "Nothing to add: every line was a ticked item or a code fence."
    if len(cleaned) > todo.ITEMS_MAX:
        return f"At most {todo.ITEMS_MAX} items per message; nothing was added."
    if not items or len(items) != len(cleaned):
        return f"Each item needs 1 to {todo.ITEM_MAX} characters; nothing was added."
    reply = await _send_items(cfg, lists[word], label, items)
    if skipped:
        noun = "line" if skipped == 1 else "lines"
        reply += f"\nSkipped {skipped} ticked or code-fence {noun}."
    return reply


async def _send_items(
    cfg: HomelabConfig, entity_id: str, label: str, items: list[str]
) -> str:
    """Add ``items`` to one list and say what Home Assistant really kept."""
    # Count what the list already holds, so an item that was there before
    # and gained no new entry is not reported as added. Best effort: an
    # unreadable list here only means the check below counts from zero.
    try:
        before = Counter(await sources.fetch_todo_items(cfg, entity_id))
    except UpstreamError:
        before = Counter()
    for n, item in enumerate(items):
        try:
            await sources.add_todo_item(cfg, entity_id, item)
        except UpstreamError as exc:
            reason = safe_label(str(exc), 80)
            if not _may_have_run(exc):
                done = f" Added: {_named(items[:n])}." if n else ""
                return (
                    f"Adding to {label} failed: {reason}.{done}"
                    f" Not added: {_named(items[n:])}."
                )
            left = items[n + 1 :]
            unsent = f" Not sent: {_named(left)}." if left else ""
            done = f" Sent, not confirmed: {_named(items[:n])}." if n else ""
            return (
                f"No answer from Home Assistant ({reason}) for: {_named([item])}. "
                f"It may be on {label} or not; check before you resend."
                f"{done}{unsent}"
            )
    # HA answers 200 even when it changed nothing (an unknown entity, say),
    # so read the list back before claiming anything.
    try:
        after = Counter(await sources.fetch_todo_items(cfg, entity_id))
    except UpstreamError as exc:
        return (
            f"Sent to {label}: {_named(items)}. Could not confirm it was saved "
            f"({safe_label(str(exc), 60)})."
        )
    # Each item counts as kept only if the list gained an entry for it.
    gained = after - before
    kept: list[str] = []
    missing: list[str] = []
    for item in items:
        if gained[item] > 0:
            gained[item] -= 1
            kept.append(item)
        else:
            missing.append(item)
    if not missing:
        return f"Added to {label}: {_named(items)}"
    head = f"Added to {label}: {_named(kept)}\n" if kept else ""
    return (
        f"{head}Not on the list: {_named(missing)}. Home Assistant accepted the "
        f"request but does not show it; check {label} before you resend."
    )


def _named(items: list[str]) -> str:
    return "; ".join(safe_label(i, 80) for i in items)


async def list_todos(cfg: HomelabConfig, word: str = "") -> str:
    """Open items on one list, or on every configured list when ``word`` is ""."""
    lists = dict(cfg.todo_lists)
    if "ha" not in cfg.configured or not lists or (word and word not in lists):
        return TODO_NOT_CONFIGURED
    words = [word] if word else [w for w in todo.LIST_LABELS if w in lists]
    parts = []
    for w in words:
        label = todo.LIST_LABELS[w]
        try:
            items = await sources.fetch_todo_items(cfg, lists[w])
        except UpstreamError as exc:
            parts.append(f"{label}: could not read ({safe_label(str(exc), 60)}).")
            continue
        parts.append(todo.render_items(label, items))
    return "\n\n".join(parts)
