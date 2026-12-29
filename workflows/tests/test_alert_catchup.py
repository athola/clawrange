"""Catch-up (TR-033): one-off messages Telegram never took are summed up in
one message once it is reachable again."""

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

import alert_catchup
import telegram
import watchdog
from brain_db import BrainDB

NOW = datetime(2026, 1, 4, 18, 0, tzinfo=UTC)


class Wire:
    """Telegram's Bot API, faked: up or down, keeping each payload."""

    def __init__(self, monkeypatch, up=True):
        self.up, self.code = up, 200
        self.payloads: list[dict] = []
        monkeypatch.setattr(telegram, "BOT_TOKEN", "t")
        monkeypatch.setattr(telegram, "CHAT_ID", "c")
        monkeypatch.setattr(telegram, "_call", self.call)

    async def call(self, method, payload, timeout=0):
        self.payloads.append(payload)
        ok = {"ok": self.code == 200}
        return httpx.Response(self.code, json=ok) if self.up else None


@pytest.fixture()
def wire(monkeypatch):
    return Wire(monkeypatch)


def add(db, source, text, *, delivered=False, ago=timedelta(hours=1)):
    """One alert row, last tried ``ago`` before NOW."""
    row = db.record_alert(source, text, delivered)
    when = (NOW - ago).isoformat()
    db._conn.execute(
        "UPDATE alerts SET created_at=?, updated_at=? WHERE id=?", (when, when, row)
    )
    db._conn.commit()
    return row


def run(db):
    return asyncio.run(alert_catchup.catch_up(db, now=NOW))


def undelivered(db):
    rows = db._conn.execute("SELECT text FROM alerts WHERE delivered=0 ORDER BY id")
    return [r[0] for r in rows]


def test_missed_messages_arrive_as_one_summary(brain_db, wire):
    add(brain_db, "weekly-income-review", "Review queued.\nClaim it.")
    add(brain_db, "paper_sleeves", "Paper sleeves failed", ago=timedelta(hours=2))
    assert run(brain_db) == 2
    assert len(wire.payloads) == 1
    text = wire.payloads[0]["text"]
    assert "2 message(s)" in text
    # Oldest first, one line each.
    assert text.index("Paper sleeves failed") < text.index("Review queued. Claim it.")
    assert undelivered(brain_db) == []
    assert run(brain_db) == 0 and len(wire.payloads) == 1


def test_summary_is_plain_text(brain_db, wire):
    """Schedule ids and cut texts hold underscores Markdown would eat."""
    add(brain_db, "homelab_deals", "a_b_c")
    run(brain_db)
    assert "parse_mode" not in wire.payloads[0]
    assert "homelab_deals" in wire.payloads[0]["text"]


def test_each_line_is_dated_and_free_of_markdown_escapes(brain_db, wire, monkeypatch):
    """A week-long window holds two of the same weekday."""
    monkeypatch.setattr("tenant_profile.operator_timezone", lambda *a, **k: "UTC")
    add(brain_db, "tier", r"\[LG] TV (media\_player) C:\dir")
    run(brain_db)
    line = wire.payloads[0]["text"].splitlines()[1]
    assert line == r"- Sun Jan 4, 5:00 PM, tier: [LG] TV (media_player) C:\dir"


def test_still_offline_changes_and_records_nothing(brain_db, wire, monkeypatch):
    monkeypatch.setattr(telegram, "_alert_sink", brain_db.record_alert)
    wire.up = False
    add(brain_db, "tier", "status")
    assert run(brain_db) == 0
    assert undelivered(brain_db) == ["status"]
    assert brain_db._conn.execute("SELECT count(*) FROM alerts").fetchone()[0] == 1


def test_delivered_summary_is_in_the_alert_log(brain_db, wire, monkeypatch):
    monkeypatch.setattr(telegram, "_alert_sink", brain_db.record_alert)
    add(brain_db, "tier", "status")
    run(brain_db)
    row = brain_db._conn.execute(
        "SELECT source, delivered FROM alerts ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert tuple(row) == ("catch-up", 1)


def test_nothing_missed_sends_nothing(brain_db, wire):
    add(brain_db, "tier", "status", delivered=True)
    assert run(brain_db) == 0 and wire.payloads == []


def test_fresh_and_old_failures_are_left_alone(brain_db, wire):
    """A sender may still be retrying; week-old news is not worth sending."""
    add(brain_db, "tier", "fresh", ago=timedelta(minutes=2))
    add(brain_db, "tier", "ancient", ago=timedelta(days=8))
    assert run(brain_db) == 0 and wire.payloads == []


@pytest.mark.parametrize("source", ["homelab_watch", "heartbeat"])
def test_senders_that_retry_themselves_are_not_repeated(brain_db, wire, source):
    add(brain_db, source, "HA is unreachable")
    assert run(brain_db) == 0 and wire.payloads == []
    assert undelivered(brain_db) == ["HA is unreachable"]


def test_a_retry_whose_text_changed_settles_the_failed_row(brain_db, wire):
    """The outbox adds lines, so the copy that got through is another row."""
    add(brain_db, "homelab_watch", "HA is unreachable")
    add(
        brain_db,
        "homelab_watch",
        "HA is unreachable; HA is back",
        delivered=True,
        ago=timedelta(minutes=30),
    )
    run(brain_db)
    assert undelivered(brain_db) == [] and wire.payloads == []


def test_one_digest_message_does_not_settle_another(brain_db, wire):
    add(brain_db, "heartbeat", "item A")
    add(brain_db, "heartbeat", "item B", delivered=True, ago=timedelta(minutes=30))
    run(brain_db)
    assert undelivered(brain_db) == ["item A"] and wire.payloads == []


def test_an_earlier_delivery_settles_nothing(brain_db, wire):
    add(brain_db, "homelab_watch", "ok", delivered=True, ago=timedelta(hours=3))
    add(brain_db, "homelab_watch", "HA is unreachable")
    run(brain_db)
    assert undelivered(brain_db) == ["HA is unreachable"]


def test_watchdog_passes_collapse_to_the_last(brain_db, wire):
    for minutes in (45, 40, 35):
        add(
            brain_db,
            "watchdog",
            f"no heartbeat for {60 - minutes}m",
            ago=timedelta(minutes=minutes),
        )
    assert run(brain_db) == 3
    text = wire.payloads[0]["text"]
    assert "25m" in text and "15m" not in text and "1 message(s)" in text
    assert undelivered(brain_db) == []


def test_a_stall_the_watchdog_still_retries_is_left_to_it(brain_db, wire):
    """Each pass is a new row (its minutes change), so an old row alone does
    not mean the watchdog gave up."""
    for minutes in (16, 12, 6, 1):
        add(
            brain_db,
            "watchdog",
            f"no heartbeat for {60 - minutes}m",
            ago=timedelta(minutes=minutes),
        )
    add(brain_db, "tier", "status")
    assert run(brain_db) == 1
    assert "watchdog" not in wire.payloads[0]["text"]
    assert len(undelivered(brain_db)) == 4


def test_a_recovered_stall_is_not_summed_up(brain_db, wire):
    add(brain_db, "watchdog", "no heartbeat for 20m")
    add(
        brain_db,
        "watchdog",
        "heartbeats recovered",
        delivered=True,
        ago=timedelta(minutes=30),
    )
    assert run(brain_db) == 0
    assert wire.payloads == [] and undelivered(brain_db) == []


def test_a_broken_watchdog_is_reported_even_after_it_recovers(
    brain_db, wire, monkeypatch
):
    """Said once and never repeated, so no later message can stand for it."""
    monkeypatch.setattr(telegram, "_alert_sink", brain_db.record_alert)
    monkeypatch.setattr(watchdog, "_failed_passes", watchdog.FAILED_PASS_ALERT - 1)
    monkeypatch.setattr(watchdog, "check", AsyncMock(side_effect=RuntimeError("x")))
    wire.up = False
    asyncio.run(watchdog.check_heartbeat())
    wire.up, wire.payloads = True, []
    brain_db.record_alert("watchdog", "heartbeats recovered", True)
    later = datetime.now(UTC) + timedelta(minutes=15)
    asyncio.run(alert_catchup.catch_up(brain_db, now=later))
    assert len(wire.payloads) == 1
    assert "passes in a row failed" in wire.payloads[0]["text"]


def test_one_sender_does_not_settle_another(brain_db, wire):
    add(brain_db, "homelab_watch", "HA is unreachable")
    add(brain_db, "watchdog", "ok", delivered=True, ago=timedelta(minutes=30))
    run(brain_db)
    assert undelivered(brain_db) == ["HA is unreachable"]


@pytest.mark.parametrize(("minutes", "summed"), [(10, 0), (12, 1)])
def test_a_message_waits_out_two_retry_passes(brain_db, wire, minutes, summed):
    add(brain_db, "tier", "status", ago=timedelta(minutes=minutes))
    assert run(brain_db) == summed


def test_the_wait_counts_from_the_last_try(brain_db, wire):
    row = add(brain_db, "tier", "status")
    recent = (NOW - timedelta(minutes=2)).isoformat()
    brain_db._conn.execute("UPDATE alerts SET updated_at=? WHERE id=?", (recent, row))
    assert run(brain_db) == 0 and wire.payloads == []


def test_a_first_hand_delivery_is_not_relabelled(brain_db):
    row = brain_db.record_alert("tier", "status", True)
    brain_db.mark_caught_up([row])
    assert brain_db.list_alerts()[0]["caught_up_at"] is None


@pytest.mark.parametrize("code", [403, 429, 500])
def test_a_refused_summary_settles_nothing(brain_db, wire, code):
    wire.code = code
    add(brain_db, "tier", "status")
    assert run(brain_db) == 0
    assert undelivered(brain_db) == ["status"]


def test_a_long_backlog_goes_out_in_parts(brain_db, wire):
    for i in range(14):
        add(brain_db, "tier", f"item-{i:02}", ago=timedelta(minutes=100 - i))
    assert run(brain_db) == alert_catchup.MAX_ITEMS
    first = wire.payloads[0]["text"]
    assert "item-00" in first and "item-13" not in first and "4 more" in first
    assert run(brain_db) == 4
    assert "item-13" in wire.payloads[1]["text"]


def test_long_messages_are_cut_and_the_summary_fits(brain_db, wire):
    for i in range(10):
        add(brain_db, "tier", f"{i} " + "x" * 9000)
    run(brain_db)
    assert len(wire.payloads[0]["text"]) <= telegram.MAX_CHARS


def test_a_new_failure_after_catch_up_is_its_own_row(brain_db):
    """Merged into the settled row, the new failure would be hidden."""
    old = brain_db.record_alert("tier", "status", False)
    brain_db.mark_caught_up([old])
    assert brain_db.record_alert("tier", "status", False) != old
    assert undelivered(brain_db) == ["status"]


def test_api_shows_what_was_caught_up(brain_db, client, monkeypatch):
    row = brain_db.record_alert("tier", "status", False)
    brain_db.mark_caught_up([row])
    out = client.get("/alerts").json()
    assert out["undelivered"] == 0
    assert out["alerts"][0]["delivered"] is True
    assert out["alerts"][0]["caught_up_at"]


def test_an_older_brain_gains_the_column(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.execute(
            """CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT,
               created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
               source TEXT NOT NULL, text TEXT NOT NULL,
               delivered INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 1)"""
        )
    db = BrainDB(str(path))
    db.init_db()
    cols = {r[1] for r in db._conn.execute("PRAGMA table_info(alerts)")}
    assert "caught_up_at" in cols


def test_maintenance_runs_the_catch_up_every_five_minutes(brain_db, wire):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import scheduler

    s = AsyncIOScheduler()
    scheduler.register_maintenance(s, brain_db)
    job = s.get_job("maintenance_alert_catch_up")
    assert job.trigger.interval == timedelta(minutes=5)
    row = brain_db.record_alert("tier", "status", False)
    hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    brain_db._conn.execute("UPDATE alerts SET updated_at=? WHERE id=?", (hour_ago, row))
    asyncio.run(job.func(**job.kwargs))
    assert "status" in wire.payloads[0]["text"]


def test_the_homelab_watch_signs_its_alerts_whatever_its_schedule_is_called(
    brain_db, wire, monkeypatch
):
    """The catch-up knows it by name as a sender that retries by itself."""
    import scheduler
    from generators import homelab_jobs
    from homelab import service
    from homelab.config import HomelabConfig

    cfg = HomelabConfig.from_block(
        {"home_assistant": {"url": "http://192.0.2.5:8123", "token": "t"}}
    )

    async def alert(db, cfg, notify):
        return {"delivered": await notify("NAS is DOWN")}

    monkeypatch.setattr(telegram, "_alert_sink", brain_db.record_alert)
    monkeypatch.setattr(homelab_jobs, "_homelab_config", lambda p: cfg)
    monkeypatch.setattr(service, "run_watch", alert)
    brain_db.upsert_schedule("3f2a9c1b", "lab", "homelab_watch", "*/5 * * * *")
    asyncio.run(
        scheduler.run_generator(
            "homelab_watch", brain_db=brain_db, schedule_id="3f2a9c1b"
        )
    )
    assert brain_db.list_alerts()[0]["source"] == "homelab_watch"


def test_a_summary_never_exceeds_what_telegram_takes(brain_db, wire):
    """Telegram counts an emoji as two; ten full lines of them would be
    refused on every pass, forever."""
    for i in range(10):
        add(brain_db, f"s{i}", "\N{ROCKET}" * 300)
    assert 0 < run(brain_db) < 10
    text = wire.payloads[0]["text"]
    assert len(text.encode("utf-16-le")) // 2 <= telegram.MAX_CHARS
    assert "more follow" in text
    while run(brain_db):
        pass
    assert undelivered(brain_db) == []


def test_one_huge_source_name_cannot_block_the_queue(brain_db, wire):
    add(brain_db, "s" * 5000, "text")
    assert run(brain_db) == 1
    assert len(wire.payloads[0]["text"]) <= telegram.MAX_CHARS


def test_messages_too_old_to_sum_up_are_counted(brain_db, wire):
    add(brain_db, "tier", "ancient", ago=timedelta(days=8))
    assert run(brain_db) == 0 and wire.payloads == []
    add(brain_db, "tier", "recent")
    assert run(brain_db) == 1
    text = wire.payloads[0]["text"]
    assert "ancient" not in text
    assert "1 older than 7 days not listed; see the alert log" in text


def test_a_shortened_message_points_to_the_alert_log(brain_db, wire):
    add(brain_db, "tier", "short")
    run(brain_db)
    assert "alert log" not in wire.payloads[0]["text"]
    add(brain_db, "tier", "long " * 100)
    run(brain_db)
    assert "Full text in the alert log" in wire.payloads[1]["text"]


# ─── a report its schedule sent again ───────────────────────────────


@pytest.fixture()
def daily(brain_db, monkeypatch):
    """A catch_up schedule firing daily, 2 hours ago; now is real time, as
    the alert log reads its own clock."""
    now = datetime.now(UTC)
    fired = now - timedelta(hours=2)
    monkeypatch.setattr("tenant_profile.operator_timezone", lambda *a, **k: "UTC")
    monkeypatch.setattr("scheduler.catch_up_ids", lambda: {"daily"})
    for name in ("daily", "other"):
        brain_db.upsert_schedule(
            name, name, "homelab_report", f"{fired.minute} {fired.hour} * * *", {}
        )

    def report(text, delivered, after, source="daily"):
        row = brain_db.record_alert(source, text, delivered)
        at = (fired + after).isoformat()
        brain_db._conn.execute(
            "UPDATE alerts SET created_at=?, updated_at=? WHERE id=?", (at, at, row)
        )
        brain_db._conn.commit()

    report.catch_up = lambda: asyncio.run(alert_catchup.catch_up(brain_db, now=now))
    return report


def test_a_report_sent_again_in_full_is_not_announced(brain_db, wire, daily):
    daily("report v1", False, timedelta(minutes=1))
    daily("report v2", True, timedelta(minutes=40))
    assert daily.catch_up() == 0
    assert wire.payloads == [] and undelivered(brain_db) == []


def test_the_next_edition_does_not_stand_for_a_lost_one(brain_db, wire, daily):
    daily("yesterday", False, timedelta(minutes=1, days=-1))
    daily("today", True, timedelta(minutes=1))
    assert daily.catch_up() == 1
    assert "yesterday" in wire.payloads[0]["text"]


def test_only_schedules_that_run_again_settle_their_reports(brain_db, wire, daily):
    daily("lost", False, timedelta(minutes=1), "other")
    daily("later", True, timedelta(minutes=40), "other")
    assert daily.catch_up() == 1
    assert "lost" in wire.payloads[0]["text"]


def test_the_missing_part_of_a_report_sent_again_is_announced(brain_db, wire, daily):
    daily("report v1", False, timedelta(minutes=1))
    daily("part one of v2", True, timedelta(minutes=40))
    daily("(part 2 of 2) rest of v2", False, timedelta(minutes=41))
    assert daily.catch_up() == 1
    text = wire.payloads[0]["text"]
    assert "rest of v2" in text and "v1" not in text


def test_a_failed_rerun_check_still_announces(brain_db, wire, daily, monkeypatch):
    def broken():
        raise RuntimeError("profile")

    monkeypatch.setattr("scheduler.catch_up_ids", broken)
    daily("report v1", False, timedelta(minutes=1))
    assert daily.catch_up() == 1
