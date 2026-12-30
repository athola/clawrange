"""APScheduler 3.x integration for marketing orchestrator.

Embeds AsyncIOScheduler in FastAPI lifespan. Jobs are reconstructed on
every boot from the brain_db `schedules` table (the source of truth),
so the scheduler uses an in-memory jobstore: a serialising jobstore
would try to persist `brain_db` itself (which holds a live sqlite
connection) and fail at startup.
"""

import asyncio
import inspect
import json
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from apscheduler.events import (
    EVENT_JOB_ERROR,
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MISSED,
    JobExecutionEvent,
)
from apscheduler.jobstores.base import JobLookupError
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

import alert_catchup
import digest
import reddit_search
import telegram
import tenant_profile
import watchdog
from clock import local_label, utcnow
from errors import UpstreamError, describe
from generators import GENERATORS
from generators.common import _record_status, _redact_urls
from watchdog import register as register_watchdog

logger = logging.getLogger("clawrange.scheduler")

StatusKind = Literal["ok", "delivery_failed", "error"]
# At the start only: a queued title may say "outage" or "missed".
_ERROR_STATUS_RE = re.compile(r"error|missed its |[\w ]+ outage,", re.IGNORECASE)
# The shapes the generators write: a bare FAILED may be part of a queued topic.
_UNDELIVERED_RE = re.compile(r"(?:^|; )FAILED telegram |; telegram FAILED \d+/\d+ msgs")


def status_kind(text: str | None) -> StatusKind:
    """Classify a stored schedule last_status.

    One reader for the /sched dashboard and the catch-up check. Errors are
    written as ``error: ...`` / ``error (...)``, a source outage as
    ``<source> outage, ...`` and a skipped fire as ``missed its ...``; a
    Telegram delivery shortfall reads ``FAILED telegram ...``, alone or after
    ``; ``, or ``ok (...; telegram FAILED 0/1 msgs)``.
    """
    s = (text or "").strip()
    if _ERROR_STATUS_RE.match(s):
        return "error"
    if _UNDELIVERED_RE.search(s):
        return "delivery_failed"
    return "ok"


def _new_state() -> dict[str, Any]:
    return {
        "status": "not_started",
        "errors": [],
        "timezone": None,
        "failing_jobs": {},
    }


# Startup outcome of init_scheduler, and the maintenance jobs whose last run
# crashed. Read by /healthz and the lifespan alert.
_STATE: dict[str, Any] = _new_state()


def scheduler_state() -> dict[str, Any]:
    """``status`` is not_started, running, degraded (running with startup
    errors or a crashing maintenance job) or failed (not running). ``errors``
    lists what went wrong at startup, ``failing_jobs`` maps each maintenance
    job whose last run crashed to its error."""
    failing = dict(_STATE.get("failing_jobs", {}))
    status = _STATE["status"]
    if failing and status == "running":
        status = "degraded"
    return {
        **_STATE,
        "status": status,
        "errors": list(_STATE["errors"]),
        "failing_jobs": failing,
    }


def _startup_error(what: str, exc: BaseException | str) -> None:
    msg = f"{what}: {exc}"
    _STATE["errors"].append(msg)
    logger.error("scheduler startup: %s", msg)


# Daily reports that must arrive even when workflows was down, or the machine
# asleep, at fire time. The jobstore is in-memory and drops a fire more than
# MISFIRE_GRACE_SECONDS late, so without this that day's rundown is lost.
# Which schedules qualify is profile config: a schedule opts in with
# `catch_up: true`.
CATCH_UP_WINDOW = timedelta(hours=4)
CATCH_UP_DELAY = timedelta(seconds=90)  # let Telegram/LLM deps settle
MISFIRE_GRACE_SECONDS = 300


def catch_up_ids() -> set[str]:
    """Schedule ids the active profile marks `catch_up: true`."""
    import tenant_profile

    profile = tenant_profile.active_profile()
    if profile is None:
        return set()
    return {str(s["id"]) for s in profile.schedules if s.get("catch_up") is True}


def _last_fire(cron: str, now: datetime, tz_name: str) -> datetime | None:
    """Most recent cron fire at or before `now`, looking back one day."""
    trigger = _cron_trigger(cron, tz_name)
    # Wall-clock times repeat when the clock goes back, so compare in UTC.
    now = now.astimezone(UTC)
    prev = None
    start = (now - timedelta(days=1)).astimezone(ZoneInfo(tz_name))
    fire = trigger.get_next_fire_time(None, start)
    while fire is not None and fire.astimezone(UTC) <= now:
        prev = fire
        fire = trigger.get_next_fire_time(fire, now)
    return prev


def _ran_since(sched: dict, fire: datetime) -> bool:
    last_run = sched.get("last_run")
    return last_run is not None and datetime.fromisoformat(last_run) >= fire


def _due_for_catch_up(sched: dict, fire: datetime) -> bool:
    """Whether nothing ran since ``fire``, or the run that did recorded a
    failed Telegram delivery.

    Any other status after the fire counts as handled, so a --reload
    restart or a crashing generator never re-sends on every boot.
    """
    return (
        not _ran_since(sched, fire)
        or status_kind(sched.get("last_status")) == "delivery_failed"
    )


def _missed_fire(sched: dict, now: datetime, tz_name: str) -> datetime | None:
    """Return the fire time a catch-up run should cover, or None: the latest
    fire, when it is within CATCH_UP_WINDOW and still due."""
    now = now.astimezone(UTC)
    prev = _last_fire(sched["cron"], now, tz_name)
    if prev is None or now - prev > CATCH_UP_WINDOW:
        return None
    return prev if _due_for_catch_up(sched, prev) else None


def _job_kwargs(sched: dict, brain_db) -> dict:
    """Generator kwargs for a schedule row.

    ``schedule_id`` is always the row's own id, so a generator records its
    status on the schedule that fired it, whatever the stored kwargs say.
    """
    kwargs = json.loads(sched.get("kwargs") or "{}")
    kwargs["brain_db"] = brain_db
    kwargs["schedule_id"] = sched["id"]
    return kwargs


def _schedule_row(brain_db, schedule_id: str | None) -> dict:
    """The schedule's row, or {}: status bookkeeping never fails a run."""
    if not schedule_id or brain_db is None:
        return {}
    try:
        return brain_db.get_schedule(schedule_id) or {}
    except Exception as exc:
        logger.warning("%s: could not read schedule: %s", schedule_id, exc)
        return {}


def _record_silent_success(kind: str, brain_db, before: dict) -> None:
    """Record "ok" for a run that finished without writing its own status.

    Kinds that take no ``schedule_id`` never write one, so an earlier error
    would show in /sched forever. A kind that does take it may stay silent
    on purpose (hot_pulse in quiet hours): then only an error is replaced.
    """
    after = _schedule_row(brain_db, before.get("id"))
    if not after or after.get("last_run") != before.get("last_run"):
        return
    never_records = "schedule_id" not in inspect.signature(GENERATORS[kind]).parameters
    if never_records or status_kind(after.get("last_status")) == "error":
        _record_status(brain_db, after["id"], "ok")


# Ids of the schedules running now, one entry per run.
_RUNNING: list[str] = []
_RUNNING_POLL_SECONDS = 1.0


async def run_generator(kind: str, **kwargs: Any) -> Any:
    """Run one generator, naming its schedule as the sender of its alerts.

    Every scheduled, caught-up and manual run goes through here, so the
    alert log (TR-030) says which schedule sent each Telegram message and
    every successful run leaves a status.
    """
    brain_db = kwargs.get("brain_db")
    running = kwargs.get("schedule_id") or kind
    before = _schedule_row(brain_db, kwargs.get("schedule_id"))
    _RUNNING.append(running)
    try:
        with telegram.alert_source(running):
            result = await GENERATORS[kind](**kwargs)
    finally:
        _RUNNING.remove(running)
    _record_silent_success(kind, brain_db, before)
    return result


async def _run_catch_up(schedule_id: str, brain_db, fire: datetime) -> None:
    """Make up for a missed ``fire``, unless a run since then already did.

    A manual run or the next cron fire can start, or finish, in the
    CATCH_UP_DELAY before this one. One still going is waited for: its
    delivery may fail.
    """
    while schedule_id in _RUNNING:
        await asyncio.sleep(_RUNNING_POLL_SECONDS)
    sched = _own_row(brain_db, schedule_id)
    if not sched or sched.get("paused") or not _due_for_catch_up(sched, fire):
        logger.info("catch-up: %s no longer needs one", schedule_id)
        return
    await run_generator(sched["kind"], **_job_kwargs(sched, brain_db))


def _own_row(brain_db, schedule_id: str) -> dict:
    """The row with exactly this id: get_schedule also matches names."""
    row = brain_db.get_schedule(schedule_id)
    return row if row and row["id"] == schedule_id else {}


def _queue_catch_up(scheduler: AsyncIOScheduler, sched: dict, brain_db, fire) -> None:
    """Queue the one catch-up run a schedule can have waiting."""
    _job_kwargs(sched, brain_db)  # raises on a row that could not run
    scheduler.add_job(
        _run_catch_up,
        "date",
        run_date=utcnow() + CATCH_UP_DELAY,
        id=f"catchup_{sched['id']}",
        name=GENERATORS[sched["kind"]].__name__,
        kwargs={"schedule_id": sched["id"], "brain_db": brain_db, "fire": fire},
        replace_existing=True,
    )
    logger.warning(
        "catch-up: %s missed its %s fire; running it soon",
        sched["id"],
        fire.isoformat(),
    )


def _queue_catch_ups(
    scheduler: AsyncIOScheduler, schedules: list, brain_db, tz_name: str
) -> None:
    now = utcnow()
    opted_in = catch_up_ids()
    for sched in schedules:
        if sched.get("paused") or sched["id"] not in opted_in:
            continue
        # One bad row (unknown kind, bad cron or kwargs) skips only itself.
        try:
            missed = _missed_fire(sched, now, tz_name)
            if missed is not None:
                _queue_catch_up(scheduler, sched, brain_db, missed)
        except Exception as exc:
            logger.warning("catch-up failed for %s: %r", sched["id"], exc)


SCAN_CACHE_MAX_AGE_DAYS = 14
ALERT_MAX_AGE_DAYS = 30


def prune_scan_cache_job(brain_db) -> None:
    """Drop dedup rows older than SCAN_CACHE_MAX_AGE_DAYS."""
    removed = brain_db.prune_scan_cache(SCAN_CACHE_MAX_AGE_DAYS)
    logger.info("maintenance: pruned %d scan_cache rows", removed)


def prune_alerts_job(brain_db) -> None:
    """Drop alert-log rows older than ALERT_MAX_AGE_DAYS (TR-030)."""
    removed = brain_db.prune_alerts(ALERT_MAX_AGE_DAYS)
    logger.info("maintenance: pruned %d alerts", removed)


async def alert_catch_up_job(brain_db) -> None:
    """Sum up messages Telegram never took, once it is reachable (TR-033)."""
    await alert_catchup.catch_up(brain_db)


# Backfill runs in a row that stored nothing before the job counts as failing:
# half an hour, so a short provider outage stays quiet.
EMBED_DRY_RUNS_ALERT = 3
_embed_dry_runs = 0


async def embed_backfill_job(brain_db) -> None:
    """Embed brain chunks that lack a vector for the configured model.

    Raises UpstreamError once EMBED_DRY_RUNS_ALERT runs in a row had chunks
    to embed and stored none, so /healthz and the digest report it.
    """
    global _embed_dry_runs
    import embeddings

    result = await embeddings.backfill(brain_db)
    if result.get("stored") or result.get("failed"):
        logger.info("maintenance: embedding backfill %s", result)
    if result.get("stored") or not result.get("failed"):
        _embed_dry_runs = 0
        return
    _embed_dry_runs += 1
    if _embed_dry_runs >= EMBED_DRY_RUNS_ALERT:
        raise UpstreamError(
            f"no vectors for {result['failed']} page chunks in the last "
            f"{_embed_dry_runs} runs; check OPENROUTER_API_KEY, EMBED_URL, "
            "EMBED_MODEL and EMBED_DIM (the log has the provider's answer)"
        )


def register_maintenance(scheduler, brain_db) -> None:
    """Internal housekeeping jobs (not tenant schedules)."""
    # Pruning twice does no harm, but a machine asleep or off at 04:15 would
    # never prune: so any lateness is fine, and each start runs it once.
    for minute, job_id, prune in (
        (15, "maintenance_prune_scan_cache", prune_scan_cache_job),
        (20, "maintenance_prune_alerts", prune_alerts_job),
    ):
        scheduler.add_job(
            prune,
            "cron",
            hour=4,
            minute=minute,
            id=job_id,
            kwargs={"brain_db": brain_db},
            misfire_grace_time=None,
            next_run_time=utcnow(),
            replace_existing=True,
        )
    scheduler.add_job(
        alert_catch_up_job,
        "interval",
        minutes=5,
        id="maintenance_alert_catch_up",
        kwargs={"brain_db": brain_db},
        replace_existing=True,
    )
    scheduler.add_job(
        embed_backfill_job,
        "interval",
        minutes=10,
        id="maintenance_embed_backfill",
        kwargs={"brain_db": brain_db},
        replace_existing=True,
    )


MAINTENANCE_PREFIX = "maintenance_"


def _job_error_listener(brain_db):
    """Handler for EVENT_JOB_ERROR and EVENT_JOB_EXECUTED.

    A crashed tenant job records ``error: ...`` on its schedule row, so /sched
    and the dashboard show the failure, and buffers one digest line so the
    operator hears about it on Telegram. A maintenance job has no row: it
    counts as failing (see ``scheduler_state``) until it next succeeds, and
    gets at most one digest line a day.
    """
    told: dict[str, date] = {}

    def maintenance_crashed(job_id: str, exc: BaseException | None) -> None:
        error = _redact_urls(f"{type(exc).__name__}: {exc}")[:300]
        _STATE.setdefault("failing_jobs", {})[job_id] = error
        today = utcnow().date()
        if told.get(job_id) == today:
            return
        name = job_id.removeprefix(MAINTENANCE_PREFIX)
        try:
            digest._digest_record(f"Maintenance job {name} crashed: {error}")
            told[job_id] = today
        except Exception as digest_exc:
            logger.warning("could not buffer crash of %s: %s", job_id, digest_exc)

    def listener(event: JobExecutionEvent) -> None:
        job_id = event.job_id or ""
        if event.code == EVENT_JOB_EXECUTED:
            _STATE.get("failing_jobs", {}).pop(job_id, None)
            return
        exc = event.exception
        logger.error("scheduled job %s crashed: %r", job_id, exc)
        if job_id.startswith(MAINTENANCE_PREFIX):
            maintenance_crashed(job_id, exc)
            return
        for prefix in ("marketing_", "catchup_"):
            if job_id.startswith(prefix):
                schedule_id = job_id[len(prefix) :]
                error = _redact_urls(f"{type(exc).__name__}: {exc}")[:300]
                try:
                    brain_db.update_schedule_status(
                        schedule_id, datetime.now(UTC).isoformat(), f"error: {error}"
                    )
                except Exception as write_exc:
                    logger.warning(
                        "could not record crash of %s: %s", job_id, write_exc
                    )
                try:
                    digest._digest_record(f"Schedule {schedule_id} crashed: {error}")
                except Exception as digest_exc:
                    logger.warning(
                        "could not buffer crash of %s: %s", job_id, digest_exc
                    )
                return

    return listener


def _missed_job_listener(scheduler: AsyncIOScheduler, brain_db, tz_name: str):
    """Handler for EVENT_JOB_MISSED: the process woke too late for a fire.

    A schedule that opted in gets the catch-up run it would get at boot. Any
    other, or one past CATCH_UP_WINDOW, records the miss as its status, so
    /sched does not keep showing the run before it.
    """

    def listener(event: JobExecutionEvent) -> None:
        prefix, _, schedule_id = (event.job_id or "").partition("_")
        if prefix not in ("marketing", "catchup"):
            return
        sched = _own_row(brain_db, schedule_id)
        if not sched or sched.get("paused"):
            return
        now = utcnow()
        fire = event.scheduled_run_time
        if prefix == "catchup":  # that time is the catch-up's own, not a fire
            fire = _last_fire(sched["cron"], now, tz_name) or fire
        if now - fire <= CATCH_UP_WINDOW and schedule_id in catch_up_ids():
            if _due_for_catch_up(sched, fire):
                _queue_catch_up(scheduler, sched, brain_db, fire)
        elif not _ran_since(sched, fire):
            # last_run stays: nothing ran.
            brain_db.update_schedule_status(
                schedule_id,
                sched.get("last_run"),
                f"missed its {local_label(fire, tz_name)} run (machine asleep or busy)",
            )

    return listener


def init_scheduler(brain_db) -> AsyncIOScheduler | None:
    """Create, populate and start the scheduler.

    Each step fails on its own: a bad timezone falls back to UTC, and a
    broken schedules table or catch-up scan still leaves the heartbeat
    watchdog and maintenance jobs running. Every failure is logged at ERROR
    and recorded in ``scheduler_state()``. Returns None only when the
    scheduler itself could not start.
    """
    _STATE.update(_new_state())
    tz_name = tenant_profile.operator_timezone()
    if not tenant_profile.valid_timezone(tz_name):
        _startup_error("timezone", f"unknown timezone {tz_name!r}, using UTC")
        tz_name = "UTC"
    _STATE["timezone"] = tz_name
    # watchdog._tz_name() already falls back to a valid zone, so check the raw
    # override: the watchdog keeps running, but /healthz still shows the typo.
    watch_override = os.getenv("HEARTBEAT_WATCH_TZ", "").strip()
    if watch_override and not tenant_profile.valid_timezone(watch_override):
        _startup_error(
            "watchdog",
            f"unknown HEARTBEAT_WATCH_TZ {watch_override!r}, "
            f"using {watchdog._tz_name()}",
        )

    try:
        scheduler = AsyncIOScheduler(
            jobstores={"default": MemoryJobStore()},
            timezone=tz_name,
            job_defaults={
                "misfire_grace_time": MISFIRE_GRACE_SECONDS,
                "coalesce": True,
            },
        )
        scheduler.add_listener(
            _job_error_listener(brain_db), EVENT_JOB_ERROR | EVENT_JOB_EXECUTED
        )
        scheduler.add_listener(
            _missed_job_listener(scheduler, brain_db, tz_name), EVENT_JOB_MISSED
        )
    except Exception as exc:
        _startup_error("create", exc)
        _STATE["status"] = "failed"
        return None

    # Heartbeat watchdog and maintenance: infrastructure, not tenant
    # schedules, so they register first and survive a broken schedules table.
    for what, register in (
        ("watchdog", lambda: register_watchdog(scheduler)),
        ("maintenance", lambda: register_maintenance(scheduler, brain_db)),
    ):
        try:
            register()
        except Exception as exc:
            _startup_error(what, exc)

    schedules: list = []
    try:
        schedules = brain_db.list_schedules()
    except Exception as exc:
        _startup_error("schedules", exc)
    for sched in schedules:
        # A schedule that cannot register (unknown kind, bad cron) would
        # otherwise just never fire while /healthz says "running".
        if not sched.get("paused") and not _register_job(scheduler, sched, brain_db):
            _startup_error(f"schedule {sched['id']}", "not registered, will not fire")
    try:
        _queue_catch_ups(scheduler, schedules, brain_db, tz_name)
    except Exception as exc:  # never let catch-up take the scheduler down
        _startup_error("catch-up", exc)

    try:
        scheduler.start()
    except Exception as exc:
        _startup_error("start", exc)
        _STATE["status"] = "failed"
        return None
    _STATE["status"] = "degraded" if _STATE["errors"] else "running"
    logger.info("Scheduler started, %d schedules (paused included)", len(schedules))
    return scheduler


def _register_job(scheduler: AsyncIOScheduler, sched: dict, brain_db) -> bool:
    """Register a single schedule as an APScheduler job; False if it could not."""

    kind = sched["kind"]
    if kind not in GENERATORS:
        logger.warning("Unknown generator kind: %s", kind)
        return False

    job_id = f"marketing_{sched['id']}"

    try:
        kwargs = _job_kwargs(sched, brain_db)
        _cron_trigger(sched["cron"], "UTC")  # raises when it can never fire
        existing = scheduler.get_job(job_id)
        if existing:
            scheduler.remove_job(job_id)

        scheduler.add_job(
            run_generator,
            "cron",
            **_parse_cron(sched["cron"]),
            args=[kind],
            name=GENERATORS[kind].__name__,
            id=job_id,
            kwargs=kwargs,
            replace_existing=True,
        )
    except Exception as exc:
        logger.warning("Failed to register job %s: %s", sched["id"], describe(exc))
        return False
    return True


def _parse_cron(cron_str: str) -> dict:
    """Parse cron expression or duration alias into APScheduler trigger kwargs.

    Supports:
      - 5-field cron: "0 9 * * *"
      - Duration aliases: "every 6h", "every 30m", "every 1d" (even
        steps only; see _EVEN_STEPS)
    """
    cron_str = cron_str.strip()

    if cron_str.lower().startswith("every "):
        return _parse_duration(cron_str)

    fields = cron_str.split()
    if len(fields) != 5:
        raise ValueError(f"Invalid cron expression: {cron_str}")

    return {
        "minute": fields[0],
        "hour": fields[1],
        "day": fields[2],
        "month": fields[3],
        "day_of_week": _translate_dow(fields[4]),
    }


# Long enough for any real date: 29 February on a given weekday can take 40
# years to come round again.
_CRON_HORIZON_YEARS = 40


def _cron_trigger(cron: str, tz_name: str) -> CronTrigger:
    """The trigger for a cron expression; ValueError when it is malformed or
    never fires (30 February).

    Asking the trigger itself would hold the event loop for a second or two
    while it walks to the year 9999, so ask one bounded by year.
    """
    fields = _parse_cron(cron)
    now = utcnow()
    years = f"{now.year}-{now.year + _CRON_HORIZON_YEARS}"
    bounded = CronTrigger(**fields, year=years, timezone="UTC")
    if bounded.get_next_fire_time(None, now) is None:
        raise ValueError("it never fires, no such date exists")
    return CronTrigger(**fields, timezone=tz_name)


_DOW_NAMES = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


def _translate_dow(field: str) -> str:
    """Standard cron day-of-week (0/7=Sun, 1=Mon) -> APScheduler names.

    APScheduler 3.x numbers Monday as 0, so numeric fields are expanded to
    explicit day names. Name-based items (mon-fri) pass through unchanged.
    """
    if field == "*":
        return field
    out: list[str] = []
    for item in field.split(","):
        if re.search(r"[A-Za-z]", item):
            out.append(item)
            continue
        base, _, step_s = item.partition("/")
        try:
            step = int(step_s) if step_s else 1
            if base == "*":
                lo, hi = 0, 6
            elif "-" in base:
                a, b = base.split("-", 1)
                lo, hi = int(a), int(b)
            else:
                lo = int(base)
                hi = 7 if step_s else lo
        except ValueError:
            raise ValueError(f"Invalid day_of_week: {field}") from None
        if step < 1 or lo < 0 or hi > 7 or lo > hi:
            raise ValueError(f"Invalid day_of_week: {field}")
        out.extend(_DOW_NAMES[d % 7] for d in range(lo, hi + 1, step))
    return ",".join(dict.fromkeys(out))


def validate_schedule(kind: str, cron: str, kwargs: dict | None) -> None:
    """Raise ValueError when a schedule could not run. Used before persisting."""
    if kind not in GENERATORS:
        raise ValueError(f"unknown kind '{kind}' (known: {sorted(GENERATORS)})")
    try:
        _cron_trigger(cron, "UTC")
    except (ValueError, TypeError) as exc:
        raise ValueError(f"invalid cron '{cron}': {exc}") from exc
    if kwargs is None:
        kwargs = {}
    if not isinstance(kwargs, dict):
        raise ValueError("kwargs must be an object")
    try:
        json.dumps(kwargs)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"kwargs must be JSON-serialisable: {exc}") from exc
    if "brain_db" in kwargs:
        raise ValueError("kwargs may not set brain_db")
    params = inspect.signature(GENERATORS[kind]).parameters
    if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        unknown = sorted(set(kwargs) - set(params))
        if unknown:
            raise ValueError(f"kwargs not accepted by {kind}: {unknown}")
    injected = {"brain_db", "schedule_id"}  # see _job_kwargs
    named = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    missing = sorted(
        name
        for name, p in params.items()
        if p.kind in named
        and p.default is inspect.Parameter.empty
        and name not in injected
        and name not in kwargs
    )
    if missing:
        raise ValueError(f"{kind} needs kwargs: {missing}")
    if kind == "hot_pulse" and "window" in kwargs:
        # The run reads it only when Reddit itself is asked, so a bad one
        # could stay unnoticed for months.
        try:
            reddit_search._parse_since_hours(kwargs["window"])
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"hot_pulse window must look like 15m, 24h or 30d, "
                f"not {str(kwargs['window'])[:20]!r}"
            ) from exc


# A "*/N" cron step restarts at every hour, day or month boundary, so only
# a step that divides the cycle gives even gaps: "every 7h" fires at
# 0,7,14,21 and then 0 again, three hours later. Month lengths vary, so
# no day step above 1 is even.
_EVEN_STEPS = {
    "m": {5, 6, 10, 12, 15, 20, 30},
    "h": {1, 2, 3, 4, 6, 8, 12, 24},
    "d": {1},
}
_UNITS = {
    **dict.fromkeys(("m", "min", "mins", "minute", "minutes"), "m"),
    **dict.fromkeys(("h", "hr", "hrs", "hour", "hours"), "h"),
    **dict.fromkeys(("d", "day", "days"), "d"),
}
_STEP_FIELD = {"m": ("minute", "hour"), "h": ("hour", "day"), "d": ("day", "month")}


def _parse_duration(duration_str: str) -> dict:
    """Convert 'every Nm|Nh|Nd' (or '30 minutes', '6 hours', '1 day') to
    cron-like interval kwargs.

    Steps that would fire at uneven gaps are rejected; write a cron
    expression for those.
    """

    match = re.fullmatch(r"every\s+(\d+)\s*([a-z]+)", duration_str.strip().lower())
    unit = _UNITS.get(match.group(2)) if match else None
    if match is None or unit is None:
        raise ValueError(
            f"Invalid duration: {duration_str} (use minutes, hours or days)"
        )

    amount = int(match.group(1))

    if unit == "m" and amount < 5:
        amount = 5
    field, cycle = _STEP_FIELD[unit]
    if amount not in _EVEN_STEPS[unit]:
        steps = ", ".join(f"{n}{unit}" for n in sorted(_EVEN_STEPS[unit]))
        raise ValueError(
            f"'{duration_str}' does not divide evenly into a {cycle}, so its "
            f"gaps would be uneven; use one of {steps} or a cron expression"
        )
    if (amount, unit) == (24, "h"):  # an hour field has no step of 24
        field, amount = "day", 1
    return {field: f"*/{amount}"}


async def add_schedule(
    scheduler: AsyncIOScheduler | None,
    brain_db,
    schedule_id: str,
    name: str,
    kind: str,
    cron: str,
    kwargs: dict | None = None,
) -> dict:
    """Add a new schedule (persists to DB and registers with APScheduler)."""
    sched = brain_db.upsert_schedule(schedule_id, name, kind, cron, kwargs)
    if scheduler:
        if sched.get("paused"):
            # Editing a paused schedule must not silently un-pause it; the
            # job is registered fresh when it is resumed.
            _remove_job(scheduler, sched["id"])
        else:
            _register_job(scheduler, sched, brain_db)
    return sched


def _remove_job(
    scheduler: AsyncIOScheduler, schedule_id: str, prefix: str = "marketing"
) -> None:
    try:
        scheduler.remove_job(f"{prefix}_{schedule_id}")
    except JobLookupError:
        pass


async def remove_schedule(
    scheduler: AsyncIOScheduler | None, brain_db, schedule_id: str
) -> bool:
    """Remove a schedule from DB and APScheduler."""
    if scheduler:
        _remove_job(scheduler, schedule_id)
        _remove_job(scheduler, schedule_id, "catchup")
    return brain_db.delete_schedule(schedule_id)


async def pause_schedule(
    scheduler: AsyncIOScheduler | None, brain_db, schedule_id: str
) -> dict | None:
    """Pause a schedule, and drop a catch-up run that is waiting."""
    if scheduler:
        _remove_job(scheduler, schedule_id, "catchup")
        try:
            scheduler.pause_job(f"marketing_{schedule_id}")
        except JobLookupError:  # paused at boot, so never registered
            pass
    return brain_db.set_schedule_paused(schedule_id, True)


async def resume_schedule(
    scheduler: AsyncIOScheduler | None, brain_db, schedule_id: str
) -> dict | None:
    """Resume a paused schedule.

    Raises ValueError, changing nothing, when its job cannot be registered:
    a schedule shown as active would then never fire.
    """
    sched = brain_db.get_schedule(schedule_id)
    # Paused schedules are not registered at boot, so resume_job alone
    # would find nothing after a restart: register from the DB row.
    if scheduler and sched and not _register_job(scheduler, sched, brain_db):
        state = "still paused" if sched.get("paused") else "will not fire"
        raise ValueError(
            f"schedule {sched['name']} could not be registered (kind "
            f"{sched['kind']}, cron '{sched['cron']}'); {state}"
        )
    return brain_db.set_schedule_paused(schedule_id, False)


async def run_schedule_now(brain_db, schedule_id: str) -> dict:
    """Force-run a schedule immediately."""
    sched = brain_db.get_schedule(schedule_id)
    if not sched:
        raise ValueError(f"Schedule not found: {schedule_id}")

    kind = sched["kind"]
    if kind not in GENERATORS:
        raise ValueError(f"Unknown generator kind: {kind}")

    try:
        await run_generator(kind, **_job_kwargs(sched, brain_db))
    except Exception as exc:
        now = datetime.now(UTC).isoformat()
        status = _redact_urls(f"error: {describe(exc)}")
        brain_db.update_schedule_status(sched["id"], now, status)
        return {"status": "error", "schedule_id": sched["id"], "error": status}
    # Generators that record their own outcome (e.g. morning_digest's
    # "delivered N/N msgs") keep it; the catch-up check depends on it. They
    # record under the schedule_id passed in, so a changed last_run means
    # this run wrote it.
    after = brain_db.get_schedule(sched["id"]) or {}
    if after.get("last_run") == sched.get("last_run"):
        brain_db.update_schedule_status(
            sched["id"], datetime.now(UTC).isoformat(), "ok"
        )
        after = {**after, "last_status": "ok"}
    last_status = after.get("last_status")
    return {
        "status": status_kind(last_status),
        "schedule_id": sched["id"],
        "last_status": last_status,
    }


def list_scheduled_jobs(scheduler: AsyncIOScheduler | None) -> list[dict]:
    """List all APScheduler jobs with next-fire times."""
    if not scheduler:
        return []
    jobs = []
    for job in scheduler.get_jobs():
        next_fire = job.next_run_time
        jobs.append(
            {
                "id": job.id,
                "name": job.name,
                "next_fire_time": next_fire.isoformat() if next_fire else None,
            }
        )
    return jobs
