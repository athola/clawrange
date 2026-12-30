"""Schedule durations and statuses."""

import asyncio

import pytest
from apscheduler.triggers.cron import CronTrigger

import llm
import scheduler as sch
from generators import common

# ─── Durations ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text", ["every 1 month", "every 6 months", "every 5 mice", "every 6h daily"]
)
def test_unknown_duration_units_are_refused(text):
    with pytest.raises(ValueError):
        sch.validate_schedule("custom_scan", text, None)


@pytest.mark.parametrize(
    ("text", "same_as"),
    [
        ("every 30 minutes", "every 30m"),
        ("every 30 min", "every 30m"),
        ("every 6 hours", "every 6h"),
        ("every 2 hrs", "every 2h"),
        ("Every 1 Day", "every 1d"),
        ("every 24h", "every 1d"),
        ("every 24 hours", "every 1d"),
    ],
)
def test_spelled_out_durations(text, same_as):
    sch.validate_schedule("custom_scan", text, None)
    assert sch._parse_cron(text) == sch._parse_cron(same_as)


@pytest.mark.parametrize("unit", ["m", "h", "d"])
def test_every_offered_step_builds_a_trigger(unit):
    for n in sch._EVEN_STEPS[unit]:
        CronTrigger(**sch._parse_cron(f"every {n}{unit}"), timezone="UTC")


# ─── Kwargs ───────────────────────────────────────────────────────


@pytest.mark.parametrize("window", ["3w", "soon", "", 15, None])
def test_an_unreadable_pulse_window_is_refused(window):
    """With Reddit retired no run reads it, so nothing else would complain."""
    with pytest.raises(ValueError, match="window"):
        sch.validate_schedule("hot_pulse", "every 15m", {"window": window})


@pytest.mark.parametrize("kwargs", [None, {}, {"window": "15m"}, {"window": "2h"}])
def test_a_readable_pulse_window_is_accepted(kwargs):
    sch.validate_schedule("hot_pulse", "every 15m", kwargs)


# ─── Statuses ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("web search outage, 0 picks (4 of 4 searches failed)", "error"),
        ("queued 'research:tome: the web search outage, explained'", "ok"),
        ("skipped: no new findings since an outage, sorry", "ok"),
        ("delivered 2/2 msgs (reddit outage)", "ok"),
    ],
)
def test_any_outage_is_an_error(text, kind):
    assert sch.status_kind(text) == kind


SILENT_KINDS = [
    "morning_scan",
    "weekly_traffic",
    "custom_scan",
    "comment_draft",
]
# These write their own outcome, which replaces the error too.
OWN_STATUS = {
    "awesome_lists_watch": "skipped: no lists configured",
    "persona_reflect": "ok (nothing suggested)",
}


def _fire(db, schedule_id):
    """What a cron fire runs, minus the timer."""
    row = db.get_schedule(schedule_id)
    asyncio.run(sch.run_generator(row["kind"], **sch._job_kwargs(row, db)))
    return db.get_schedule(schedule_id)


@pytest.mark.parametrize(
    ("kind", "status"), [*((k, "ok") for k in SILENT_KINDS), *OWN_STATUS.items()]
)
def test_a_good_run_clears_an_earlier_error(db, monkeypatch, kind, status):
    async def no_llm(*a, **k):
        return "none"

    monkeypatch.setattr(llm, "_llm_call", no_llm)
    db.upsert_schedule("s", "S", kind, "0 9 * * *")
    db.update_schedule_status("s", "2026-01-01T00:00:00+00:00", "error: boom")
    row = _fire(db, "s")
    assert row["last_status"] == status
    assert sch.status_kind(status) == "ok"
    assert row["last_run"] > "2026-01-01T00:00:00+00:00"


def _generator(monkeypatch, fn):
    monkeypatch.setitem(sch.GENERATORS, "fake", fn)


def test_a_status_the_generator_wrote_is_kept(db, monkeypatch):
    async def fake(brain_db, schedule_id=None, **kwargs):
        common._record_status(brain_db, schedule_id, "FAILED telegram 0/1 msgs")

    _generator(monkeypatch, fake)
    db.upsert_schedule("s", "S", "fake", "0 9 * * *")
    assert _fire(db, "s")["last_status"] == "FAILED telegram 0/1 msgs"


def test_a_quiet_generator_keeps_its_note_but_not_an_old_error(db, monkeypatch):
    """hot_pulse stays silent on purpose through quiet hours."""

    async def fake(brain_db, schedule_id=None, **kwargs):
        return None

    _generator(monkeypatch, fake)
    db.upsert_schedule("s", "S", "fake", "0 9 * * *")
    note = "quiet hours (entered at 00:00 UTC, resume 05:00)"
    db.update_schedule_status("s", "2026-01-01T00:00:00+00:00", note)
    assert _fire(db, "s")["last_status"] == note
    db.update_schedule_status("s", "2026-01-02T00:00:00+00:00", "error: boom")
    assert _fire(db, "s")["last_status"] == "ok"


def test_a_crash_is_not_recorded_as_ok(db, monkeypatch):
    async def fake(brain_db, **kwargs):
        raise RuntimeError("boom")

    _generator(monkeypatch, fake)
    db.upsert_schedule("s", "S", "fake", "0 9 * * *")
    with pytest.raises(RuntimeError):
        _fire(db, "s")
    assert db.get_schedule("s")["last_status"] is None
