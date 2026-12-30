"""Missed schedule fires: the clock change, a late wake, pause and delete."""

import asyncio
import signal
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import digest
import scheduler as sch

# ─── The clock change ─────────────────────────────────────────────


@pytest.fixture()
def _alarm():
    """A loop that never ends fails the test instead of hanging the suite."""

    def stop(*_):
        raise TimeoutError("still looking for the last fire")

    old = signal.signal(signal.SIGALRM, stop)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)


@pytest.mark.parametrize("cron", ["30 1 * * *", "0 * * * *", "*/20 * * * *"])
@pytest.mark.parametrize(
    ("tz", "day"),
    [
        ("America/New_York", datetime(2026, 11, 1)),
        ("Europe/London", datetime(2026, 10, 25)),
        ("America/New_York", datetime(2026, 3, 8)),
    ],
)
def test_last_fire_through_a_clock_change(_alarm, cron, tz, day):
    zone = ZoneInfo(tz)
    minutes = {"30 1 * * *": {30}, "0 * * * *": {0}, "*/20 * * * *": {0, 20, 40}}
    for half_hours in range(0, 60):
        now = day.replace(tzinfo=zone).astimezone(UTC) + timedelta(
            minutes=30 * half_hours + 7
        )
        # The oracle walks back in real time, one minute a step.
        at = now.replace(second=0)
        while not (
            at.astimezone(zone).minute in minutes[cron]
            and (cron != "30 1 * * *" or at.astimezone(zone).hour == 1)
        ):
            at -= timedelta(minutes=1)
        last = sch._last_fire(cron, now.astimezone(zone), tz)
        if at < now - timedelta(days=1):
            assert last is None
        else:
            assert last is not None and last.astimezone(UTC) == at


def test_the_window_is_real_time_across_a_clock_change():
    """00:30 to 04:15 is 4 h 45 min on the night the clock goes back."""
    zone = ZoneInfo("America/New_York")
    sched = {"cron": "30 0 * * *", "last_run": None}
    now = datetime(2026, 11, 1, 4, 15, tzinfo=zone)
    assert sch._missed_fire(sched, now, "America/New_York") is None


# ─── A late wake ──────────────────────────────────────────────────


@pytest.fixture()
def rig(db, monkeypatch):
    """A running scheduler around one fake report, with the event loop the
    caller drives. ``rig.fire_late`` moves a job's due time into the past,
    which is what the scheduler sees after the machine slept."""
    monkeypatch.setattr(sch, "_STATE", sch._new_state())
    monkeypatch.setattr(sch, "CATCH_UP_DELAY", timedelta(0))
    monkeypatch.setattr(sch.tenant_profile, "operator_timezone", lambda: "UTC")
    monkeypatch.setattr(sch, "catch_up_ids", lambda: {"rep"})
    return Rig(db, monkeypatch)


class Rig:
    def __init__(self, db, monkeypatch):
        self.db = db
        self.ran: list[str] = []
        self.gate: asyncio.Event | None = None
        self.result = "delivered 1/1 msgs"

        async def report(brain_db, schedule_id=None, **kwargs):
            self.ran.append(schedule_id)
            if self.gate is not None:
                await self.gate.wait()
            sch._record_status(brain_db, schedule_id, self.result)

        monkeypatch.setitem(sch.GENERATORS, "report", report)
        monkeypatch.setattr(sch, "_RUNNING_POLL_SECONDS", 0.02)

    def add(self, schedule_id):
        # A fire half a day away, so nothing runs unless a test makes it.
        far = datetime.now(UTC) + timedelta(hours=12)
        self.db.upsert_schedule(
            schedule_id, schedule_id, "report", f"{far:%M %H} * * *"
        )
        self.db.update_schedule_status(
            schedule_id, (datetime.now(UTC) - timedelta(days=1)).isoformat(), "ok"
        )

    def start(self):
        self.scheduler = sch.init_scheduler(self.db)
        return self.scheduler

    def fire_late(self, job_id, **late):
        due = datetime.now(UTC) - timedelta(**late)
        self.scheduler.modify_job(job_id, next_run_time=due)

    async def until(self, done):
        """Wait for ``done()``, for a few seconds at most."""
        for _ in range(500):
            if done():
                return
            await asyncio.sleep(0.01)

    async def settle(self):
        await asyncio.sleep(0.2)

    async def catch_up_waits(self):
        """Miss the fire and leave the catch-up run queued."""
        self.fire_late("marketing_rep", minutes=10)
        await self.until(lambda: self.scheduler.get_job("catchup_rep"))
        assert self.scheduler.get_job("catchup_rep") is not None

    async def catch_up_now(self):
        self.scheduler.modify_job("catchup_rep", next_run_time=datetime.now(UTC))
        await self.until(lambda: self.scheduler.get_job("catchup_rep") is None)
        await self.settle()

    def status(self, schedule_id):
        return self.db.get_schedule(schedule_id)["last_status"]


@pytest.mark.asyncio
async def test_a_late_wake_runs_an_opted_in_report_once(rig):
    rig.add("rep")
    rig.start()
    try:
        rig.fire_late("marketing_rep", minutes=10)
        await rig.until(lambda: rig.ran)
        await rig.settle()
        assert rig.ran == ["rep"]
        assert rig.status("rep") == "delivered 1/1 msgs"
        assert rig.scheduler.get_job("marketing_rep").next_run_time is not None
    finally:
        rig.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_a_late_wake_marks_the_other_schedules(rig):
    rig.add("plain")
    before = rig.db.get_schedule("plain")["last_run"]
    rig.start()
    try:
        rig.fire_late("marketing_plain", minutes=10)
        await rig.until(lambda: rig.status("plain") != "ok")
        assert rig.ran == []
        assert rig.status("plain").startswith("missed its ")
        assert sch.status_kind(rig.status("plain")) == "error"
        assert rig.db.get_schedule("plain")["last_run"] == before
    finally:
        rig.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_a_wake_after_the_window_marks_instead_of_running(rig):
    rig.add("rep")
    rig.start()
    try:
        rig.fire_late("marketing_rep", hours=5)
        await rig.until(lambda: rig.status("rep") != "ok")
        assert rig.ran == []
        assert rig.status("rep").startswith("missed its ")
    finally:
        rig.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_id", ["rep", "plain"])
async def test_a_manual_run_after_the_fire_covers_it(rig, schedule_id):
    rig.add(schedule_id)
    rig.start()
    try:
        await sch.run_schedule_now(rig.db, schedule_id)
        rig.fire_late(f"marketing_{schedule_id}", minutes=10)
        await rig.settle()
        assert rig.ran == [schedule_id]
        assert rig.status(schedule_id) == "delivered 1/1 msgs"
    finally:
        rig.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [True, False])
async def test_a_manual_run_while_the_catch_up_waits_covers_it(
    rig, monkeypatch, finished
):
    monkeypatch.setattr(sch, "CATCH_UP_DELAY", timedelta(hours=1))
    rig.add("rep")
    rig.start()
    try:
        await rig.catch_up_waits()
        rig.gate = asyncio.Event()
        manual = asyncio.create_task(sch.run_schedule_now(rig.db, "rep"))
        if finished:
            rig.gate.set()
            await manual
        await rig.until(lambda: rig.ran)
        await rig.catch_up_now()
        rig.gate.set()
        await manual
        await rig.settle()
        assert rig.ran == ["rep"]
        assert sch._RUNNING == []
    finally:
        rig.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_a_manual_run_that_cannot_deliver_leaves_the_catch_up_due(
    rig, monkeypatch
):
    monkeypatch.setattr(sch, "CATCH_UP_DELAY", timedelta(hours=1))
    rig.add("rep")
    rig.start()
    try:
        await rig.catch_up_waits()
        rig.gate = asyncio.Event()
        manual = asyncio.create_task(sch.run_schedule_now(rig.db, "rep"))
        await rig.until(lambda: rig.ran)
        await rig.catch_up_now()
        assert rig.ran == ["rep"]  # it waits for the manual run
        rig.result = "FAILED telegram 0/1 msgs"
        rig.gate.set()
        await manual
        rig.result = "ok"
        await rig.until(lambda: len(rig.ran) == 2)
        assert rig.ran == ["rep", "rep"]
        await rig.until(lambda: rig.status("rep") == "ok")
        assert rig.status("rep") == "ok"
    finally:
        rig.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_sleeping_through_the_boot_catch_up_still_runs_it_once(rig):
    """Down at the fire, then asleep in the seconds before the catch-up: the
    job the boot queued is itself missed."""
    now = datetime.now(UTC)
    rig.add("rep")
    rig.db.upsert_schedule(
        "rep", "rep", "report", f"{now - timedelta(minutes=30):%M %H} * * *"
    )
    rig.start()
    try:
        assert rig.scheduler.get_job("catchup_rep") is not None
        rig.fire_late("catchup_rep", minutes=20)
        await rig.until(lambda: rig.ran)
        await rig.settle()
        assert rig.ran == ["rep"]
    finally:
        rig.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_a_missed_maintenance_job_touches_no_schedule(rig, caplog):
    rig.add("rep")
    rig.start()
    try:
        rig.fire_late("maintenance_embed_backfill", minutes=9)
        await rig.settle()
        assert "was missed by" in caplog.text
        assert (rig.ran, rig.status("rep")) == ([], "ok")
    finally:
        rig.scheduler.shutdown(wait=False)


def _old_deal(db):
    db.mark_seen("homelab_deal", "old", "p")
    db._conn.execute("UPDATE scan_cache SET seen_at = '2000-01-01T00:00:00+00:00'")
    db._conn.commit()


def _old_alert(db):
    row = db.record_alert("watchdog", "old", True)
    db._conn.execute(
        "UPDATE alerts SET updated_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
        (row,),
    )
    db._conn.commit()


def _old_rows(db):
    return db._conn.execute(
        "SELECT (SELECT count(*) FROM scan_cache) + (SELECT count(*) FROM alerts)"
    ).fetchone()[0]


@pytest.mark.asyncio
async def test_old_rows_go_when_the_service_starts(rig):
    """It may have been down at every 04:15."""
    _old_deal(rig.db)
    _old_alert(rig.db)
    rig.start()
    try:
        await rig.until(lambda: _old_rows(rig.db) == 0)
        assert _old_rows(rig.db) == 0
        # The nightly run stays.
        job = rig.scheduler.get_job("maintenance_prune_scan_cache")
        assert (job.next_run_time.hour, job.next_run_time.minute) == (4, 15)
    finally:
        rig.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job_id", "add"),
    [
        ("maintenance_prune_scan_cache", _old_deal),
        ("maintenance_prune_alerts", _old_alert),
    ],
)
async def test_a_prune_missed_in_sleep_runs_after_waking(rig, job_id, add):
    rig.start()
    try:
        await rig.settle()  # the run at start
        add(rig.db)
        rig.fire_late(job_id, hours=4)
        await rig.until(lambda: _old_rows(rig.db) == 0)
        assert _old_rows(rig.db) == 0
    finally:
        rig.scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_every_schedule_may_start_a_few_minutes_late(rig):
    """The library's own limit is one second, so a busy loop would lose runs."""
    rig.add("rep")
    rig.start()
    try:
        job = rig.scheduler.get_job("marketing_rep")
        assert job.misfire_grace_time == sch.MISFIRE_GRACE_SECONDS == 300
    finally:
        rig.scheduler.shutdown(wait=False)


# ─── Pause and delete ─────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [sch.pause_schedule, sch.remove_schedule])
async def test_pause_and_delete_drop_a_waiting_catch_up(rig, monkeypatch, stop):
    monkeypatch.setattr(sch, "CATCH_UP_DELAY", timedelta(hours=1))
    rig.add("rep")
    rig.start()
    try:
        await rig.catch_up_waits()
        await stop(rig.scheduler, rig.db, "rep")
        assert rig.scheduler.get_job("catchup_rep") is None
    finally:
        rig.scheduler.shutdown(wait=False)


# ─── Schedules that cannot work ───────────────────────────────────


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({"kind": "pipeline", "cron": "0 9 * * *"}, "connector"),
        ({"kind": "custom_scan", "cron": "0 0 30 2 *"}, "never fires"),
        ({"kind": "custom_scan", "cron": "0 0 31 4,6,9,11 *"}, "never fires"),
    ],
)
def test_a_schedule_that_cannot_work_is_refused(client, brain_db, body, why):
    start = time.process_time()
    r = client.post("/sched", json={"id": "x", "name": "x", **body})
    assert r.status_code == 400
    assert why in r.json()["detail"]
    assert brain_db.get_schedule("x") is None
    assert time.process_time() - start < 0.5  # it holds the event loop


@pytest.mark.parametrize("cron", ["0 0 29 2 *", "0 0 29 2 mon", "0 0 31 * *"])
def test_a_rare_date_is_accepted(cron):
    sch.validate_schedule("custom_scan", cron, {})


def test_pipeline_with_its_connector_is_accepted():
    sch.validate_schedule("pipeline", "0 9 * * *", {"connector": "leads"})


@pytest.mark.asyncio
async def test_a_stored_schedule_that_never_fires_is_reported(db, monkeypatch):
    monkeypatch.setattr(sch, "_STATE", sch._new_state())
    db.upsert_schedule("never", "never", "custom_scan", "0 0 30 2 *")
    s = sch.init_scheduler(db)
    try:
        assert any("never" in e for e in sch.scheduler_state()["errors"])
    finally:
        s.shutdown(wait=False)


# ─── Crash lines ──────────────────────────────────────────────────


def test_a_crash_line_the_digest_could_not_take_is_tried_again(db, monkeypatch):
    from apscheduler.events import EVENT_JOB_ERROR, JobExecutionEvent

    monkeypatch.setattr(sch, "_STATE", sch._new_state())
    listener = sch._job_error_listener(db)
    crash = JobExecutionEvent(
        EVENT_JOB_ERROR, "maintenance_x", "default", None, exception=ValueError("x")
    )
    lines: list[str] = []

    def full_disk(_line):
        raise OSError("disk full")

    monkeypatch.setattr(digest, "_digest_record", full_disk)
    listener(crash)
    monkeypatch.setattr(digest, "_digest_record", lines.append)
    listener(crash)
    listener(crash)
    assert len(lines) == 1
