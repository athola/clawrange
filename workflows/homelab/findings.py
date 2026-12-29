"""The watcher: ``evaluate`` turns an observation into alerts. Pure.

Rules (see docs/homelab-guide.md, "What It Does"): the first successful
observation of a source only learns a baseline; a failed source never
changes what was learned; alerts fire on transitions, once.
"""

from __future__ import annotations

import copy
import fnmatch
import re
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import NamedTuple

from errors import NO_ANSWER

from .models import (
    SOURCES,
    Alert,
    Census,
    Device,
    EntityState,
    Monitor,
    Observation,
    WatchConfig,
    WatchState,
)
from .parse import aware, parse_time, safe_label

SOURCE_LABELS = {
    "ha": "Home Assistant",
    "kuma": "Uptime Kuma",
    "census": "Network census",
}
# Reports count both; only "unavailable" ever alerts ("unknown" is routine
# for a sensor that has not reported yet).
UNAVAILABLE_STATES = frozenset({"unavailable", "unknown"})
ALERT_STATES = frozenset({"unavailable"})
STALE_PARTS = {
    "ports": "Router port scan",
    "router": "Router info",
    "kev": "KEV feed",
}
FLOOD_NAMES = 5
KEV_NOTE = "KEV lists no affected versions; check MikroTik's advisory."


def is_ignored(entity_id: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(entity_id, p) for p in patterns)


class WatchedEntities(NamedTuple):
    """Home Assistant entities the watch looks at, and those with no state."""

    watched: list[EntityState]
    unavailable: list[EntityState]
    unknown: list[EntityState]


def split_watched(
    entities: Iterable[EntityState], ignore: tuple[str, ...]
) -> WatchedEntities:
    """The one place that counts states, so every surface gives one number."""
    watched = [e for e in entities if not is_ignored(e.entity_id, ignore)]
    return WatchedEntities(
        watched,
        [e for e in watched if e.state in ALERT_STATES],
        [e for e in watched if e.state in UNAVAILABLE_STATES - ALERT_STATES],
    )


def _flood_names(names: list[str]) -> str:
    """The first few names of a flood, and how many are left out."""
    more = len(names) - FLOOD_NAMES
    tail = f" and {more} more" if more > 0 else ""
    return ", ".join(names[:FLOOD_NAMES]) + tail


def _ports_text(ports: list[int] | tuple[int, ...] | set[int]) -> str:
    return ", ".join(str(p) for p in sorted(ports)) or "none"


# Sources reached over this machine's own network. The census is served on an
# internal Docker network, so being offline never explains its failure.
NETWORK_SOURCES = frozenset({"ha", "kuma"})


def unanswered(obs: Observation) -> bool:
    """A network source failed without answering: this machine may be offline."""
    return any(_unanswered(obs, source) for source in NETWORK_SOURCES)


def _unanswered(obs: Observation, source: str) -> bool:
    return (
        source in NETWORK_SOURCES
        and source in obs.configured
        and getattr(obs, source) is None
        and obs.errors.get(source, "").startswith(NO_ANSWER)
    )


class Offline(NamedTuple):
    """A stretch with no internet on this machine."""

    since: datetime
    checks: int
    ended: datetime | None = None


def track_offline(
    was: Offline | None, online: bool, now: datetime, threshold: int
) -> tuple[Offline | None, Offline | None]:
    """The stretch still open, and one that just ended and is worth announcing.

    One shorter than ``threshold`` checks is forgotten, like a source that
    fails once.
    """
    if not online:
        return Offline(was.since if was else now, (was.checks if was else 0) + 1), None
    if was is None or was.checks < threshold:
        return None, None
    return None, was._replace(ended=now)


# In ``muted``: every Home Assistant entity and Kuma monitor (quiet mode).
MUTE_ALL = "*"


def mute_key(source: str, ident: str) -> str:
    """The ``muted`` entry for one HA entity ("ha") or Kuma monitor ("kuma")."""
    return f"{source}:{ident}"


def _is_muted(muted: frozenset[str], source: str, ident: str) -> bool:
    return MUTE_ALL in muted or mute_key(source, ident) in muted


def evaluate(
    state: WatchState,
    obs: Observation,
    cfg: WatchConfig,
    muted: frozenset[str] = frozenset(),
    offline: bool = False,
) -> tuple[WatchState, list[Alert]]:
    """Return the next state and the alerts this observation produces.

    Muting never loses an alert, it only puts it off. A muted HA entity is
    never marked alerted and a muted Kuma monitor's *down* status is not
    recorded, so one still down when its mute ends alerts on the next pass,
    and one that recovered in the meantime says nothing. Under ``MUTE_ALL``
    (quiet mode) source health and the census are held the same way: a
    failure is counted but not announced, a recovery of an announced outage
    waits, and the census baseline is left untouched, so whatever is still
    true when quiet mode ends alerts then.

    With ``offline`` (this machine has no internet) a network source that
    did not answer is not counted as failing: nothing was learned about it.
    Network sources that all go silent share one alert, and so do ones that
    all return in the same pass; one that returns alone gets its own line.
    """
    new = copy.deepcopy(state)
    alerts: list[Alert] = []
    quiet = MUTE_ALL in muted
    joint = frozenset() if quiet else _joint(new, obs, cfg, alerts, offline)
    for source in SOURCES:
        if source not in obs.configured:
            continue
        if source in joint and getattr(obs, source) is None:
            continue
        if getattr(obs, source) is None:
            if offline and _unanswered(obs, source):
                continue
            if quiet:
                new.failures[source] = new.failures.get(source, 0) + 1
            else:
                _source_failed(new, source, cfg, alerts, obs.errors.get(source, ""))
            continue
        if not quiet:
            _source_ok(new, source, alerts)
        elif source not in new.down_alerted:
            new.failures.pop(source, None)  # _source_ok, minus its alert
        if source == "ha":
            _ha(new, obs, cfg, alerts, muted)
        elif source == "kuma":
            _kuma(new, obs, cfg, alerts, muted)
        elif not quiet:
            _census(new, obs, cfg, alerts)
    return new, alerts


# ─── source health ──────────────────────────────────────────────────


_CREDENTIAL_ERROR = re.compile(r"HTTP (401|403)\b")


def _down_text(source: str, count: int, reason: str) -> str:
    """Say why, by class only: the raw reason is never echoed into chat."""
    label = SOURCE_LABELS[source]
    streak = f"{count} failed checks in a row"
    if m := _CREDENTIAL_ERROR.match(reason):
        return (
            f"{label} rejected the credentials (HTTP {m.group(1)}); {streak}. "
            "Check the token and its permissions."
        )
    if reason.startswith("TLS verification failed"):
        return (
            f"{label} TLS verification failed; {streak}. "
            "Check the certificate or the CA certificate setting."
        )
    return f"{label} is unreachable ({streak}). Check the workflows logs."


def _joint(
    st: WatchState,
    obs: Observation,
    cfg: WatchConfig,
    alerts: list[Alert],
    offline: bool,
) -> frozenset[str]:
    """Handle every network source failing, or returning, in the same pass.

    Separate outages at the same moment are unlikely: the host they share is
    down, or this machine left the home network. The two look alike from
    here, so the alert names both. Returns the sources it took care of.
    """
    group = [s for s in SOURCES if s in NETWORK_SOURCES and s in obs.configured]
    if len(group) < 2 or offline:
        return frozenset()
    names = " and ".join(SOURCE_LABELS[s] for s in group)
    if all(s in st.down_alerted for s in group):
        if all(getattr(obs, s) is not None for s in group):
            for source in group:
                st.failures.pop(source, None)
                st.down_alerted.remove(source)
            alerts.append(Alert(group[0], "network:recovered", f"{names} are back."))
            return frozenset(group)
        return frozenset()
    if any(s in st.down_alerted for s in group) or not all(
        _unanswered(obs, s) for s in group
    ):
        return frozenset()
    for source in group:
        st.failures[source] = st.failures.get(source, 0) + 1
    # The shorter streak: one blip of the second source proves nothing.
    count = min(st.failures[s] for s in group)
    if count >= cfg.source_down_after:
        st.down_alerted.extend(group)
        alerts.append(
            Alert(
                group[0],
                "network:down",
                f"{names} both stopped answering ({count} failed checks in a "
                "row), but this machine's internet works. It is probably on "
                "another network, or the host or network they run on is down.",
            )
        )
    return frozenset(group)


def _source_failed(
    st: WatchState,
    source: str,
    cfg: WatchConfig,
    alerts: list[Alert],
    reason: str = "",
) -> None:
    st.failures[source] = st.failures.get(source, 0) + 1
    count = st.failures[source]
    if count >= cfg.source_down_after and source not in st.down_alerted:
        st.down_alerted.append(source)
        alerts.append(
            Alert(source, f"{source}:down", _down_text(source, count, reason))
        )


def _source_ok(st: WatchState, source: str, alerts: list[Alert]) -> None:
    st.failures.pop(source, None)
    if source in st.down_alerted:
        st.down_alerted.remove(source)
        alerts.append(
            Alert(source, f"{source}:recovered", f"{SOURCE_LABELS[source]} is back.")
        )


# ─── Home Assistant ─────────────────────────────────────────────────


# Longer than this between two reads of Home Assistant and nobody was looking
# (the watch runs every 5 minutes).
CHECK_GAP = timedelta(minutes=12)


def _ha(
    st: WatchState,
    obs: Observation,
    cfg: WatchConfig,
    alerts: list[Alert],
    muted: frozenset[str] = frozenset(),
):
    assert obs.ha is not None
    first = not st.learned.get("ha")
    st.learned["ha"] = True
    names = {
        e.entity_id: e.name
        for e in obs.ha
        if e.state in ALERT_STATES and not is_ignored(e.entity_id, cfg.ignore_entities)
    }
    bad = set(names)
    st.ha_unavailable_since = {
        k: v for k, v in st.ha_unavailable_since.items() if k in bad
    }
    st.ha_alerted = [k for k in st.ha_alerted if k in bad]
    changed = {e.entity_id: e.last_changed for e in obs.ha}
    last_read = parse_time(st.ha_read_at)
    gap = last_read is None or obs.now - last_read > CHECK_GAP
    st.ha_read_at = obs.now.isoformat()
    for entity_id in bad:
        since = parse_time(st.ha_unavailable_since.get(entity_id))
        moved = changed[entity_id]
        if since is None:
            # Also for a stored time that does not parse, or it never alerts.
            since = obs.now
        elif gap and moved is not None and since < moved <= obs.now:
            # It came back and failed again while nothing was checked. Without
            # a gap, a device that keeps restarting would never alert.
            since = moved
        st.ha_unavailable_since[entity_id] = since.isoformat()
    if first:
        # Already down when the baseline was learned: known-down. It alerts
        # only after it recovers and fails again (recovery clears the mark).
        st.ha_alerted = sorted(bad)
        return
    limit = timedelta(minutes=cfg.unavailable_after_minutes)
    crossed = sorted(
        e
        for e in bad
        if e not in st.ha_alerted
        and not _is_muted(muted, "ha", e)
        and obs.now - (parse_time(st.ha_unavailable_since[e]) or obs.now) >= limit
    )
    if not crossed:
        return
    st.ha_alerted.extend(crossed)
    minutes = cfg.unavailable_after_minutes
    if len(crossed) > cfg.flood_threshold:
        shown = _flood_names([safe_label(names[e]) for e in crossed])
        alerts.append(
            Alert(
                "ha",
                "ha:unavailable:flood",
                f"{len(crossed)} Home Assistant entities unavailable for "
                f"{minutes}+ min: {shown}",
            )
        )
        return
    for entity_id in crossed:
        alerts.append(
            Alert(
                "ha",
                f"ha:unavailable:{entity_id}",
                f"{safe_label(names[entity_id])} ({safe_label(entity_id)}) "
                f"has been unavailable for {minutes}+ min",
            )
        )


# ─── Uptime Kuma ────────────────────────────────────────────────────


def _kuma(
    st: WatchState,
    obs: Observation,
    cfg: WatchConfig,
    alerts: list[Alert],
    muted: frozenset[str] = frozenset(),
):
    assert obs.kuma is not None
    first = not st.learned.get("kuma")
    st.learned["kuma"] = True
    down: list[Monitor] = []
    up: list[Monitor] = []
    for mon in obs.kuma:
        if mon.status not in (0, 1):  # pending, maintenance, unknown: ignore
            continue
        if not first and _is_muted(muted, "kuma", mon.id):
            # Down is not recorded, so it is compared once unmuted; up is
            # recorded silently, so a recovery during the mute says nothing.
            if mon.status == 1:
                st.kuma_status[mon.id] = 1
            continue
        # A monitor first seen after the baseline is assumed to have been up.
        prev = st.kuma_status.get(mon.id, 1)
        st.kuma_status[mon.id] = mon.status
        if first or prev == mon.status:
            continue
        (down if mon.status == 0 else up).append(mon)
    for key, text, changed in (("down", "DOWN", down), ("up", "back up", up)):
        if len(changed) > cfg.flood_threshold:
            shown = _flood_names([safe_label(m.name) for m in changed])
            alerts.append(
                Alert(
                    "kuma",
                    f"kuma:{key}:flood",
                    f"{len(changed)} Uptime Kuma monitors are {text}: {shown}",
                )
            )
            continue
        for mon in changed:
            alerts.append(
                Alert(
                    "kuma",
                    f"kuma:{key}:{mon.id}",
                    f"{safe_label(mon.name)} is {text}",
                )
            )


# ─── census: devices, ports, router, KEV, freshness ─────────────────


def _census(st: WatchState, obs: Observation, cfg: WatchConfig, alerts: list[Alert]):
    cen = obs.census
    assert cen is not None
    first = not st.learned.get("census")
    now_iso = obs.now.isoformat()
    if cen.devices:
        # An empty census is no baseline: the first real one is learned
        # quietly instead of alerting on every device.
        st.learned["census"] = True
        if first:
            st.census_baseline_at = now_iso

    new_devices: list[Device] = []
    for device in sorted(cen.devices, key=lambda d: d.mac):
        if device.mac in st.known_macs:
            continue
        st.known_macs[device.mac] = now_iso
        if first or device.randomized:
            continue
        new_devices.append(device)
    _new_devices(new_devices, cfg, alerts)

    # Some entries unreadable: good enough to compare, never to learn from.
    if st.baseline_ports is not None or "ports" not in cen.part_errors:
        _ports(st, cen.mgmt_ports, alerts, partial="ports" in cen.part_errors)

    if cen.router_version is not None:
        if st.router_version is not None and st.router_version != cen.router_version:
            alerts.append(
                Alert(
                    "census",
                    "census:router",
                    f"RouterOS version changed: {safe_label(st.router_version)} "
                    f"to {safe_label(cen.router_version)}",
                )
            )
        st.router_version = cen.router_version

    if cen.kev is not None:
        version = safe_label(st.router_version or "") or "unknown"
        seen = set(st.seen_kev)
        fresh = sorted(
            (e for e in cen.kev if e.cve_id not in seen), key=lambda e: e.cve_id
        )
        if st.kev_learned:
            # Reviewed entries are remembered as seen but never alerted.
            for entry in (e for e in fresh if e.cve_id not in cfg.kev_reviewed):
                alerts.append(
                    Alert(
                        "census",
                        f"census:kev:{entry.cve_id}",
                        f"New MikroTik KEV entry {safe_label(entry.cve_id)} "
                        f"(added {safe_label(entry.date_added)}): "
                        f"{safe_label(entry.name, 60)}. "
                        f"Router runs {version}. {KEV_NOTE}",
                    )
                )
        st.kev_learned = True
        st.seen_kev = sorted(seen | {e.cve_id for e in cen.kev})

    age = obs.now - aware(cen.when)
    when_iso = aware(cen.when).isoformat()
    if age > timedelta(hours=cfg.census_max_age_hours) and (
        st.stale_alerted_when != when_iso
    ):
        st.stale_alerted_when = when_iso
        alerts.append(
            Alert(
                "census",
                "census:stale",
                f"Network census is stale: last run {age.total_seconds() / 3600:.0f}h "
                f"ago (limit {cfg.census_max_age_hours}h). Is the scanner running?",
            )
        )
    _stale_parts(st, cen, obs.now, cfg, alerts)


def _stale_parts(
    st: WatchState,
    cen: Census,
    now: datetime,
    cfg: WatchConfig,
    alerts: list[Alert],
) -> None:
    """Each optional file has its own ``when``; alert once per stale value."""
    limit = timedelta(hours=cfg.census_max_age_hours)
    for part, label in STALE_PARTS.items():
        when = getattr(cen, f"{part}_when")
        if when is None:
            continue
        when_iso = aware(when).isoformat()
        age = now - aware(when)
        if age <= limit or st.stale_parts.get(part) == when_iso:
            continue
        st.stale_parts[part] = when_iso
        alerts.append(
            Alert(
                "census",
                f"census:stale:{part}",
                f"{label} is stale: last run {age.total_seconds() / 3600:.0f}h "
                f"ago (limit {cfg.census_max_age_hours}h). Is the scanner running?",
            )
        )


def _new_devices(fresh: list[Device], cfg: WatchConfig, alerts: list[Alert]) -> None:
    if len(fresh) > cfg.flood_threshold:
        shown = _flood_names([safe_label(d.hostname) or d.mac for d in fresh])
        alerts.append(
            Alert(
                "census",
                "census:new:flood",
                f"{len(fresh)} new devices on the network: {shown}",
            )
        )
        return
    for device in fresh:
        host = safe_label(device.hostname) or "no hostname"
        alerts.append(
            Alert(
                "census",
                f"census:new:{device.mac}",
                f"New device: {host} ({device.mac}) at {safe_label(device.ip)} "
                f"on {safe_label(device.interface) or 'unknown interface'}",
            )
        )


def _ports(
    st: WatchState,
    current: tuple[int, ...] | None,
    alerts: list[Alert],
    *,
    partial: bool = False,
) -> None:
    if current is None:
        return
    now_ports = sorted(set(current))
    if partial and st.baseline_ports is not None:
        # A scan with unreadable entries can show that a port opened, never
        # that one closed: what it leaves out stays as last known.
        known = st.baseline_ports if st.alerted_ports is None else st.alerted_ports
        now_ports = sorted({*now_ports, *known})
        if now_ports == st.baseline_ports:
            return
    if st.baseline_ports is None:
        st.baseline_ports = now_ports
        st.alerted_ports = None
        return
    if now_ports == st.baseline_ports:
        if st.alerted_ports is not None:
            st.alerted_ports = None
            alerts.append(
                Alert(
                    "census",
                    "census:ports:recovered",
                    "Router management ports are back to baseline: "
                    f"{_ports_text(now_ports)}",
                )
            )
        return
    if st.alerted_ports == now_ports:
        return
    st.alerted_ports = now_ports
    base = set(st.baseline_ports)
    alerts.append(
        Alert(
            "census",
            "census:ports",
            "Router management ports changed: "
            f"opened {_ports_text(set(now_ports) - base)}; "
            f"closed {_ports_text(base - set(now_ports))} "
            f"(baseline {_ports_text(base)})",
        )
    )
