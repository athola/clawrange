"""Regression tests for the PR #11 heartbeat, watchdog and digest findings."""

import asyncio
import json
import logging
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

import chat_commands
import digest
import heartbeat
import llm_proxy
import research_router
import watchdog
from brain_db import BrainDB
from errors import UpstreamError
from tests.helpers import beat


@pytest.fixture()
def db(brain_db):
    return brain_db


@pytest.fixture()
def quiet(monkeypatch):
    """A heartbeat with known balance, no proactive layers due and no
    Telegram: only the behaviour under test runs."""
    monkeypatch.setattr(
        llm_proxy, "_check_openrouter_balance", AsyncMock(return_value=50.0)
    )
    now = time.monotonic()
    heartbeat._proactive_state["stale_tasks"] = now
    heartbeat._proactive_state["llm_thinking"] = now
    monkeypatch.setattr(heartbeat, "_llm_retry_counts", {})
    monkeypatch.setattr(heartbeat, "_balance_unknown_since", None)
    monkeypatch.setattr("telegram.notify", AsyncMock(return_value=True))


def _backdate(db, task_id: str, column: str, hours: float) -> None:
    stamp = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    db._conn.execute(f"UPDATE tasks SET {column} = ? WHERE id = ?", (stamp, task_id))
    db._conn.commit()


# ─── #23: web-search keywords match whole words ───────────────────


class TestWebKeywordsWordBoundary:
    @pytest.mark.parametrize(
        "desc",
        [
            "Ask John about the invoice",
            "Summarize technology choices for the homelab",
            "Review the brain entries for Johnson",
        ],
    )
    def test_hn_inside_a_word_is_not_web(self, desc):
        assert heartbeat._task_needs_web(desc) is False

    @pytest.mark.parametrize(
        "desc",
        [
            "Check HN for posts about sqlite",
            "What's new on hn today",
            "Search for skrills mentions",
            "Find online reviews",
            "Trending on x.com",
        ],
    )
    def test_whole_keywords_still_match(self, desc):
        assert heartbeat._task_needs_web(desc) is True

    @pytest.mark.parametrize(
        "desc",
        [
            # No research_router target word, so these reach the LLM; the
            # substring match used to give them web search via "search".
            "Research competitor pricing for the homelab NAS",
            "Keep researching rack options under $300",
            "Searching for a cheaper UPS",
        ],
    )
    def test_research_inflections_still_need_web(self, desc):
        assert heartbeat._task_needs_web(desc) is True


# ─── #26 / G5: LLM outage re-pends instead of completing ──────────


class TestLlmUnavailable:
    def test_work_task_raises_when_llm_unreachable(self, brain_db):
        with (
            patch.object(llm_proxy, "_llm_call", AsyncMock(return_value=None)),
            patch.object(heartbeat, "_build_work_prompt", AsyncMock(return_value="P")),
        ):
            with pytest.raises(heartbeat.LLMUnavailable) as info:
                asyncio.run(heartbeat._llm_work_task("Send weekly invoice", brain_db))
        assert isinstance(info.value, UpstreamError)

    @pytest.mark.usefixtures("quiet")
    def test_outage_repends_task_with_one_digest_line(self, db, brain_db):
        task = db.create_task("Summarize standup notes", source="user")
        with patch.object(llm_proxy, "_llm_call", AsyncMock(return_value=None)):
            beat(brain_db=brain_db)
            beat(brain_db=brain_db)
        after = db.get_task(task["id"])
        assert after["status"] == "pending"
        lines = [ln for ln in digest._digest_state["lines"] if task["id"] in ln]
        assert len(lines) == 1
        assert "Could not reach" not in (after["result"] or "")

    @pytest.mark.usefixtures("quiet")
    def test_outage_gives_up_after_retry_limit(self, db, brain_db):
        task = db.create_task("Summarize standup notes")
        with patch.object(llm_proxy, "_llm_call", AsyncMock(return_value=None)):
            for _ in range(heartbeat.LLM_RETRY_LIMIT):
                beat(brain_db=brain_db)
        after = db.get_task(task["id"])
        assert after["status"] == "failed"
        assert "LLM" in after["result"]

    @pytest.mark.usefixtures("quiet")
    def test_recovery_completes_and_resets_counter(self, db, brain_db):
        task = db.create_task("Summarize standup notes")
        with patch.object(llm_proxy, "_llm_call", AsyncMock(return_value=None)):
            beat(brain_db=brain_db)
        with patch.object(llm_proxy, "_llm_call", AsyncMock(return_value="done")):
            beat(brain_db=brain_db)
        assert db.get_task(task["id"])["status"] == "completed"
        assert task["id"] not in heartbeat._llm_retry_counts

    @pytest.mark.usefixtures("quiet")
    def test_scanner_upstream_error_marks_failed(self, db, brain_db):
        task = db.create_task("Scan reddit for skrills: pain points")
        with patch.object(
            heartbeat.research_router,
            "_try_marketing_scan",
            AsyncMock(side_effect=UpstreamError("reddit unreachable")),
        ):
            beat(brain_db=brain_db)
        after = db.get_task(task["id"])
        assert after["status"] == "failed"
        assert "reddit unreachable" in after["result"]

    @pytest.mark.usefixtures("quiet")
    def test_research_upstream_error_marks_failed(self, db, brain_db):
        """A plain UpstreamError from the research path is a failure, not
        an LLM outage: never re-pended."""
        task = db.create_task("Research sqlite-vec on GitHub")
        with (
            patch.object(
                heartbeat.research_router,
                "_try_marketing_scan",
                AsyncMock(return_value=None),
            ),
            patch.object(
                heartbeat.research_router,
                "_try_research_task",
                AsyncMock(side_effect=UpstreamError("all channels failed")),
            ),
        ):
            beat(brain_db=brain_db)
        after = db.get_task(task["id"])
        assert after["status"] == "failed"
        assert "all channels failed" in after["result"]
        assert task["id"] not in heartbeat._llm_retry_counts

    @pytest.mark.usefixtures("quiet")
    def test_falsy_scanner_result_is_not_repended(self, db, brain_db):
        """Only the LLM-unreachable path re-pends; an empty scan result is a
        result."""
        task = db.create_task("Scan reddit for skrills: pain points")
        with patch.object(
            heartbeat.research_router,
            "_try_marketing_scan",
            AsyncMock(return_value=""),
        ):
            beat(brain_db=brain_db)
        assert db.get_task(task["id"])["status"] == "completed"


# ─── brain_db: release and reap ───────────────────────────────────


class TestTaskReleaseAndReap:
    def test_release_moves_active_back_to_pending(self, db):
        task = db.create_task("x")
        db.claim_task(task["id"])
        released = db.release_task(task["id"])
        assert released["status"] == "pending"
        assert released["claimed_at"] is None

    def test_release_rejects_non_active(self, db):
        task = db.create_task("x")
        with pytest.raises(ValueError):
            db.release_task(task["id"])

    def test_claim_stamps_claimed_at(self, db):
        task = db.create_task("x")
        assert db.claim_task(task["id"])["claimed_at"]

    def test_reaps_old_active_tasks(self, db):
        task = db.create_task("research:tome: old dig")
        db.claim_task(task["id"])
        _backdate(db, task["id"], "claimed_at", 30)
        reaped = db.fail_stale_active(hours=6)
        assert [t["id"] for t in reaped] == [task["id"]]
        assert db.get_task(task["id"])["status"] == "failed"

    def test_fresh_claim_on_old_task_is_not_reaped(self, db):
        """A task pending for days and claimed a minute ago is still running."""
        task = db.create_task("research:tome: slow dig")
        _backdate(db, task["id"], "created_at", 72)
        db.claim_task(task["id"])
        assert db.fail_stale_active(hours=6) == []
        assert db.get_task(task["id"])["status"] == "active"

    def test_legacy_active_without_claim_stamp_uses_created_at(self, db):
        task = db.create_task("research:tome: legacy")
        db._conn.execute(
            "UPDATE tasks SET status = 'active', claimed_at = NULL WHERE id = ?",
            (task["id"],),
        )
        db._conn.commit()
        _backdate(db, task["id"], "created_at", 30)
        assert [t["id"] for t in db.fail_stale_active(hours=6)] == [task["id"]]

    def test_migration_adds_claimed_at_to_old_schema(self, tmp_path):
        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, description TEXT NOT NULL,"
            " priority INTEGER DEFAULT 3, status TEXT DEFAULT 'pending',"
            " source TEXT DEFAULT 'system', result TEXT, created_at TEXT NOT NULL,"
            " completed_at TEXT)"
        )
        conn.commit()
        conn.close()
        old = BrainDB(str(path))
        old.init_db()
        task = old.create_task("x")
        assert "claimed_at" in old.claim_task(task["id"])

    @pytest.mark.usefixtures("quiet")
    def test_heartbeat_reaps_with_digest_line(self, db, brain_db):
        task = db.create_task("research:tome: stuck dig")
        db.claim_task(task["id"])
        _backdate(db, task["id"], "claimed_at", 30)
        beat(brain_db=brain_db)
        assert db.get_task(task["id"])["status"] == "failed"
        assert any(
            task["id"] in ln and "active" in ln for ln in digest._digest_state["lines"]
        )


# ─── #35 / S9: the stale-task nudge is created once ───────────────


def _nudges(db) -> list[dict]:
    return [
        t
        for t in db.list_tasks()
        if t["description"].startswith(heartbeat.STALE_NUDGE_PREFIX)
    ]


class TestStaleNudgeDedup:
    @pytest.fixture(autouse=True)
    def _setup(self, quiet, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_LLM_SUGGEST", "0")

    def _scan(self, *, brain_db):
        # Bypass the 30-minute timer so each heartbeat runs the stale scan.
        heartbeat._proactive_state.pop("stale_tasks", None)
        with patch.object(llm_proxy, "_llm_call", AsyncMock(return_value="Looked.")):
            beat(brain_db=brain_db)

    def test_three_heartbeats_create_one_nudge(self, db, brain_db):
        stale = db.create_task("research:tome: waits for the bridge")
        _backdate(db, stale["id"], "created_at", 5)
        self._scan(brain_db=brain_db)  # creates the nudge
        self._scan(brain_db=brain_db)  # works the nudge (heartbeat-owned)
        self._scan(brain_db=brain_db)  # scans again: must not re-create it
        assert len(_nudges(db)) == 1

    def test_nudge_does_not_count_itself(self, db, brain_db):
        old_nudge = db.create_task(f"{heartbeat.STALE_NUDGE_PREFIX} 1 task(s) old")
        _backdate(db, old_nudge["id"], "created_at", 30)
        # The only stale pending task is a 30h-old nudge, past the dedup
        # window; it must not trigger a fresh nudge about itself.
        with patch.object(heartbeat, "_next_heartbeat_task", return_value=None):
            heartbeat._proactive_state.pop("stale_tasks", None)
            beat(brain_db=brain_db)
        assert len(_nudges(db)) == 1


class TestStaleNudgeClosesWithLiveQueue:
    """The scan only runs when no heartbeat-owned task is pending, so the
    nudge can only ever be about other consumers. An LLM asked to "review
    the queue" has no queue tools and answered "First, let me check..."."""

    @pytest.fixture(autouse=True)
    def _setup(self, quiet, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_LLM_SUGGEST", "0")

    def test_nudge_names_each_waiting_task_by_owner_without_the_llm(self, db, brain_db):
        """GIVEN a tome task and an operator draft waiting over 4 hours
        WHEN the heartbeat creates and then works the stale nudge
        THEN it closes from the live queue, naming who each task waits on,
        and never calls the LLM."""
        tome = db.create_task("research:tome: stuck behind the bridge")
        draft = db.create_task("[DRAFT] income: weekly strategy review")
        for t in (tome, draft):
            _backdate(db, t["id"], "created_at", 5)
        llm = AsyncMock(return_value="First, let me check the queue")
        with patch.object(llm_proxy, "_llm_call", llm):
            heartbeat._proactive_state.pop("stale_tasks", None)
            beat(brain_db=brain_db)  # creates the nudge
            beat(brain_db=brain_db)  # works it
        (nudge,) = _nudges(db)
        assert nudge["status"] == "completed"
        result = nudge["result"].lower()
        tome_part, _, you_part = result.partition("waiting on you")
        assert "tome bridge" in tome_part and tome["id"] in tome_part
        assert draft["id"] in you_part
        assert "clawrange-tome-bridge" in result  # where to look
        llm.assert_not_awaited()

    def test_nudge_lists_heartbeat_owned_work_separately(self, db):
        """GIVEN a stale task the heartbeat itself owns (it was skipped,
        e.g. the claim raced, so the scan still ran)
        WHEN the nudge is closed
        THEN that task is listed under Heartbeat, not as waiting on you."""
        own = db.create_task("Summarize the open deals")
        _backdate(db, own["id"], "created_at", 50)
        nudge = db.create_task(f"{heartbeat.STALE_NUDGE_PREFIX} 1 task(s) old")
        result = asyncio.run(heartbeat._run_heartbeat_task(nudge, db, 50.0))
        assert f"Heartbeat: #{own['id']} (2d)" in result
        assert "Waiting on you" not in result
        assert "Tome bridge" not in result

    def test_nudge_reports_a_cleared_queue(self, db):
        """GIVEN the stale tasks finished before the nudge was worked
        THEN the nudge says so rather than repeating a stale count."""
        nudge = db.create_task(f"{heartbeat.STALE_NUDGE_PREFIX} 1 task(s) old")
        result = asyncio.run(heartbeat._run_heartbeat_task(nudge, db, 50.0))
        assert "no task" in result.lower()


# ─── #51: tier-recovery alerts are per tier ───────────────────────


class TestAlertDedup:
    @pytest.mark.usefixtures("quiet")
    def test_each_tripped_tier_gets_its_own_alert(self, db, monkeypatch, brain_db):
        monkeypatch.setenv("HEARTBEAT_LLM_SUGGEST", "0")
        done = db.create_task("Investigate tier recovery: openrouter-free")
        db.claim_task(done["id"])
        db.complete_task(done["id"], "ok")
        monkeypatch.setattr(
            llm_proxy,
            "_circuit_open",
            lambda name, probe=True: name in {"openrouter-free", "claude-sub"},
        )
        beat(brain_db=brain_db)
        descs = [t["description"] for t in db.list_tasks()]
        assert descs.count("Investigate tier recovery: claude-sub") == 1
        assert descs.count("Investigate tier recovery: openrouter-free") == 1


class TestTierRecoveryNote:
    TASK = "Investigate tier recovery: claude-sub"

    def test_recovered_only_after_a_success(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(llm_proxy.time, "monotonic", lambda: now[0])
        for _ in range(llm_proxy.CIRCUIT_FAILURE_THRESHOLD):
            llm_proxy._fail("claude-sub", "HTTP 502")
        assert "TRIPPED" in heartbeat._status_alert_result(self.TASK, 50.0)
        now[0] += 600
        note = heartbeat._status_alert_result(self.TASK, 50.0)
        assert "recovered" not in note
        assert "not tried again since it failed (HTTP 502)" in note
        llm_proxy._record_success("claude-sub")
        assert "recovered" in heartbeat._status_alert_result(self.TASK, 50.0)


# ─── #30: unknown balance raises one alert ────────────────────────


class TestUnknownBalanceAlert:
    @pytest.fixture(autouse=True)
    def _setup(self, quiet, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_LLM_SUGGEST", "0")
        monkeypatch.setenv("OPENROUTER_API_KEY", "k")
        monkeypatch.setattr(
            llm_proxy, "_check_openrouter_balance", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            llm_proxy, "_balance_status", {"ok_at": None, "error": "HTTP 503"}
        )
        # Unreadable for longer than the alert threshold.
        monkeypatch.setattr(
            heartbeat,
            "_balance_unknown_since",
            time.monotonic() - heartbeat.BALANCE_UNKNOWN_ALERT_SECS - 1,
        )

    def test_brief_lookup_failure_does_not_alert(self, db, monkeypatch, brain_db):
        monkeypatch.setattr(heartbeat, "_balance_unknown_since", None)
        with patch.object(heartbeat, "_next_heartbeat_task", return_value=None):
            beat(brain_db=brain_db)
        assert self._alerts(db) == []

    def _alerts(self, db):
        return [
            t
            for t in db.list_tasks()
            if t["description"].lower().startswith("balance unknown alert:")
        ]

    def test_failed_lookup_creates_one_alert(self, db, brain_db):
        with patch.object(heartbeat, "_next_heartbeat_task", return_value=None):
            beat(brain_db=brain_db)
            beat(brain_db=brain_db)
        alerts = self._alerts(db)
        assert len(alerts) == 1
        assert heartbeat._is_status_alert(alerts[0]["description"])

    def test_no_key_means_no_alert(self, db, monkeypatch, brain_db):
        monkeypatch.delenv("OPENROUTER_API_KEY")
        with patch.object(heartbeat, "_next_heartbeat_task", return_value=None):
            beat(brain_db=brain_db)
        assert self._alerts(db) == []

    def test_unknown_alert_does_not_suppress_low_alert(self, db, monkeypatch, brain_db):
        with patch.object(heartbeat, "_next_heartbeat_task", return_value=None):
            beat(brain_db=brain_db)
            monkeypatch.setattr(
                llm_proxy, "_check_openrouter_balance", AsyncMock(return_value=1.0)
            )
            beat(brain_db=brain_db)
        assert any(
            t["description"].startswith("Low balance alert:") for t in db.list_tasks()
        )

    def test_status_alert_reports_lookup_error(self):
        text = heartbeat._status_alert_result("Balance unknown alert: x", None)
        assert "HTTP 503" in text

    def test_system_state_shows_lookup_error(self, db, brain_db):
        text = asyncio.run(heartbeat._gather_system_state(brain_db))
        assert "unknown (lookup failed: HTTP 503)" in text
        assert "not configured" not in text


# ─── #29 / #21: watchdog ──────────────────────────────────────────

CHICAGO = ZoneInfo("America/Chicago")


def _chicago(hour: int, minute: int = 0, day: int = 15) -> datetime:
    return datetime(2026, 1, day, hour, minute, tzinfo=CHICAGO)


@pytest.fixture()
def wd(monkeypatch, tmp_path):
    monkeypatch.setenv("SCHEDULER_TZ", "America/Chicago")
    monkeypatch.delenv("HEARTBEAT_WATCH_TZ", raising=False)
    monkeypatch.setenv("HEARTBEAT_WATCH_STATE", str(tmp_path / "watchdog.json"))
    monkeypatch.setenv("HEARTBEAT_SEEN_PATH", str(tmp_path / "seen.json"))
    monkeypatch.setattr(watchdog, "_failed_passes", 0, raising=False)
    return tmp_path


def _seen(tmp_path, **stamp) -> None:
    (tmp_path / "seen.json").write_text(json.dumps(stamp))


def _check(dt: datetime, notify) -> str | None:
    return asyncio.run(watchdog.check(now_ts=dt.timestamp(), now_dt=dt, notify=notify))


def _state(tmp_path) -> dict:
    return json.loads((tmp_path / "watchdog.json").read_text())


class TestWatchdogRecovery:
    def test_window_close_is_not_a_recovery(self, wd):
        """OpenClaw died at 14:00, alert at 14:30; at 20:00 the gate closes
        but OpenClaw is still down: no 'recovered' notice."""
        dead = _chicago(14).timestamp()
        _seen(wd, ts=dead, done_ts=dead)
        notify = AsyncMock(return_value=True)
        assert _check(_chicago(14, 30), notify) == "alerted"
        assert _check(_chicago(20, 5), notify) is None
        assert notify.await_count == 1
        assert _state(wd)["alerting"] is True

    def test_next_morning_without_heartbeat_is_not_a_recovery(self, wd):
        dead = _chicago(14).timestamp()
        _seen(wd, ts=dead, done_ts=dead)
        notify = AsyncMock(return_value=True)
        _check(_chicago(14, 30), notify)
        # 08:05 next day: inside the grace period, still no heartbeat.
        assert _check(_chicago(8, 5, day=16), notify) is None
        assert _state(wd)["alerting"] is True
        for minute in (10, 15):
            assert _check(_chicago(8, minute, day=16), notify) is None
        # Still dead after the grace: re-alert (yesterday's alert is old).
        assert _check(_chicago(8, 20, day=16), notify) == "realerted"

    def test_heartbeat_after_alert_recovers(self, wd):
        dead = _chicago(14).timestamp()
        _seen(wd, ts=dead, done_ts=dead)
        notify = AsyncMock(return_value=True)
        _check(_chicago(14, 30), notify)
        back = _chicago(14, 40).timestamp()
        _seen(wd, ts=back, done_ts=back)
        assert _check(_chicago(14, 45), notify) == "recovered"


class TestWatchdogCompletionStamp:
    def test_arrivals_without_completion_alert(self, wd):
        """Heartbeats arrive but the handler raises every time: the
        arrival stamp is fresh, the completion stamp is not."""
        now = _chicago(12)
        _seen(wd, ts=now.timestamp() - 60, done_ts=now.timestamp() - 3600)
        notify = AsyncMock(return_value=True)
        assert _check(now, notify) == "alerted"
        text = notify.await_args.args[0]
        assert "not completed" in text
        assert "msp-workflows" in text and "msp-openclaw" not in text

    def test_legacy_stamp_without_done_ts_uses_arrival(self, wd):
        now = _chicago(12)
        _seen(wd, ts=now.timestamp() - 60)
        assert _check(now, AsyncMock(return_value=True)) is None

    def test_arrival_stamp_keeps_completion_stamp(self, wd):
        digest.record_heartbeat_done(now=100.0)
        digest.record_heartbeat_seen(now=200.0)
        data = json.loads((wd / "seen.json").read_text())
        assert data == {"ts": 200.0, "done_ts": 100.0}

    @pytest.mark.usefixtures("quiet")
    def test_handler_stamps_completion(self, wd, brain_db):
        beat(brain_db=brain_db)
        data = json.loads((wd / "seen.json").read_text())
        assert data["done_ts"] is not None

    @pytest.mark.usefixtures("quiet")
    def test_handler_failure_leaves_completion_stale(self, wd, monkeypatch, brain_db):
        monkeypatch.setattr(
            digest, "_digest_due", lambda now=None: (_ for _ in ()).throw(OSError())
        )
        with pytest.raises(OSError):
            beat(brain_db=brain_db)
        data = json.loads((wd / "seen.json").read_text())
        assert data.get("done_ts") is None
        assert data["ts"] is not None


class TestWatchdogAlertDelivery:
    def test_first_alert_is_delivered(self, wd):
        _seen(wd, ts=_chicago(9).timestamp(), done_ts=_chicago(9).timestamp())
        notify = AsyncMock(return_value=True)
        assert _check(_chicago(10), notify) == "alerted"
        notify.assert_awaited_once()
        assert "no heartbeat for 60m" in notify.await_args.args[0]
        state = _state(wd)
        assert state["alerting"] is True
        assert state["last_alert_ts"] == _chicago(10).timestamp()

    def test_failed_alert_is_logged_and_retried(self, wd, caplog):
        _seen(wd, ts=_chicago(9).timestamp(), done_ts=_chicago(9).timestamp())
        with caplog.at_level(logging.WARNING, logger="clawrange.watchdog"):
            assert _check(_chicago(10), AsyncMock(return_value=False)) is None
        assert "not delivered" in caplog.text
        assert _check(_chicago(10, 5), AsyncMock(return_value=True)) == "alerted"


class TestWatchdogTimezone:
    def test_bad_watch_tz_falls_back_at_register(self, wd, monkeypatch, caplog):
        monkeypatch.setenv("HEARTBEAT_WATCH_TZ", "America/Denvr")
        scheduler = MagicMock()
        with caplog.at_level(logging.ERROR, logger="clawrange.watchdog"):
            watchdog.register(scheduler)
        scheduler.add_job.assert_called_once()
        assert "America/Denvr" in caplog.text
        assert watchdog._tz_name() == "America/Chicago"

    def test_watch_tz_unset_uses_operator_timezone(self, wd):
        assert watchdog._tz_name() == "America/Chicago"

    def test_valid_watch_tz_overrides_operator_timezone(self, wd, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_WATCH_TZ", "Europe/Berlin")
        assert watchdog._tz_name() == "Europe/Berlin"

    def test_bad_watch_tz_and_bad_operator_tz_fall_back_to_utc(self, wd, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_WATCH_TZ", "Not/AZone")
        monkeypatch.setenv("SCHEDULER_TZ", "Also/NotAZone")
        assert watchdog._tz_name() == "UTC"

    def test_bad_watch_tz_does_not_break_a_pass(self, wd, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_WATCH_TZ", "Not/AZone")
        _seen(wd, ts=time.time(), done_ts=time.time())
        assert asyncio.run(watchdog.check(notify=AsyncMock())) is None

    def test_alert_after_repeated_failed_passes(self, wd, monkeypatch):
        monkeypatch.setattr(watchdog, "check", AsyncMock(side_effect=RuntimeError("x")))
        notify = AsyncMock(return_value=True)
        monkeypatch.setattr("telegram.notify", notify)
        for _ in range(watchdog.FAILED_PASS_ALERT):
            asyncio.run(watchdog.check_heartbeat())
        notify.assert_awaited_once()
        assert "watchdog" in notify.await_args.args[0].lower()
        # Further failures do not repeat the alert.
        asyncio.run(watchdog.check_heartbeat())
        notify.assert_awaited_once()

    def test_successful_pass_resets_failure_count(self, wd, monkeypatch):
        monkeypatch.setattr(watchdog, "_failed_passes", 2)
        monkeypatch.setattr(watchdog, "check", AsyncMock(return_value=None))
        asyncio.run(watchdog.check_heartbeat())
        assert watchdog._failed_passes == 0


# ─── #51 / #15: digest state ──────────────────────────────────────


@pytest.fixture()
def fresh_digest(monkeypatch, tmp_path):
    path = tmp_path / "digest.json"
    monkeypatch.setenv("HEARTBEAT_DIGEST_STATE", str(path))
    monkeypatch.setattr(digest, "_digest_state", {"lines": [], "last_flush": None})
    return path


class TestDigestState:
    def test_corrupt_state_is_kept_aside(self, fresh_digest, caplog):
        fresh_digest.write_text('{"lines": ["undelivered item"')
        with caplog.at_level(logging.ERROR, logger="clawrange.digest"):
            digest._digest_record("new item")
        aside = fresh_digest.with_name(fresh_digest.name + ".corrupt")
        assert "undelivered item" in aside.read_text()
        assert [r.name for r in caplog.records if "corrupt" in r.getMessage()] == [
            "clawrange.digest"
        ]
        assert digest._digest_state["lines"] == ["new item"]

    def test_bad_clock_keeps_lines(self, fresh_digest):
        fresh_digest.write_text(json.dumps({"lines": ["kept"], "last_flush": "x"}))
        digest._digest_load()
        assert digest._digest_state["lines"] == ["kept"]

    def test_failed_sends_cannot_grow_the_buffer_forever(
        self, fresh_digest, monkeypatch
    ):
        """Telegram unset or failing: every flush re-buffers everything."""
        monkeypatch.setattr(digest, "HEARTBEAT_DIGEST_MAX_LINES", 5)
        for i in range(8):
            digest._digest_record(f"item {i}")
        _msgs, _text, owners, taken = digest._digest_take_ex(time.time(), None, [])
        digest._digest_commit(taken, owners, set(range(len(owners))))
        lines = digest._digest_state["lines"]
        assert len(lines) == 5
        assert "4 older digest item(s) dropped" in lines[0]
        assert lines[1:] == ["item 4", "item 5", "item 6", "item 7"]
        assert lines[-1] == "item 7"
        # A second failed flush folds the old marker into the new count.
        for i in range(8, 10):
            digest._digest_record(f"item {i}")
        _msgs, _text, owners, taken = digest._digest_take_ex(time.time(), None, [])
        digest._digest_commit(taken, owners, set(range(len(owners))))
        lines = digest._digest_state["lines"]
        assert len(lines) == 5
        assert "6 older digest item(s) dropped" in lines[0]
        assert lines[-1] == "item 9"

    def test_footer_shows_unknown_balance(self, fresh_digest):
        digest._digest_record("item")
        _m, text, _o, _t = digest._digest_take_ex(
            time.time(), None, [], balance="unknown (lookup failed: HTTP 503)"
        )
        assert "OpenRouter balance: unknown (lookup failed: HTTP 503)" in text

    def test_footer_omits_unconfigured_balance(self, fresh_digest):
        digest._digest_record("item")
        _m, text, _o, _t = digest._digest_take_ex(
            time.time(), None, [], balance="not configured"
        )
        assert "OpenRouter balance" not in text


# ─── #14: split modules log under their own names ─────────────────


class TestModuleLoggers:
    @pytest.mark.parametrize(
        ("module", "name"),
        [
            (heartbeat, "clawrange.heartbeat"),
            (digest, "clawrange.digest"),
            (chat_commands, "clawrange.chat_commands"),
            (research_router, "clawrange.research_router"),
        ],
    )
    def test_module_has_its_own_logger(self, module, name):
        assert module.logger.name == name
        source = Path(module.__file__).read_text()
        assert "llm_proxy.logger" not in source
        assert "print(" not in source

    def test_heartbeat_suggestion_logs_under_heartbeat(
        self, monkeypatch, caplog, brain_db
    ):
        monkeypatch.setattr(
            heartbeat, "_build_thinking_prompt", lambda s, c="", brain_db=None: "p"
        )
        monkeypatch.setattr(
            llm_proxy, "_llm_call", AsyncMock(return_value="Draft a caching post")
        )
        with caplog.at_level(logging.INFO, logger="clawrange.heartbeat"):
            assert asyncio.run(
                heartbeat._llm_suggest_task(["caching"], brain_db=brain_db)
            ) == ("Draft a caching post")
        assert [r.name for r in caplog.records if "suggested" in r.getMessage()] == [
            "clawrange.heartbeat"
        ]


# ─── Limits from the environment ──────────────────────────────────


class TestLimitsFromTheEnvironment:
    @pytest.mark.parametrize("value", ["0", "-1", "", "x"])
    def test_a_limit_that_is_no_limit_falls_back(self, monkeypatch, value):
        monkeypatch.setenv("HEARTBEAT_WORK_DEADLINE", value)
        assert heartbeat._positive_env("HEARTBEAT_WORK_DEADLINE", 90.0) == 90.0

    def test_a_positive_limit_is_used(self, monkeypatch):
        monkeypatch.setenv("HEARTBEAT_WORK_DEADLINE", "0.5")
        assert heartbeat._positive_env("HEARTBEAT_WORK_DEADLINE", 90.0) == 0.5

    @pytest.mark.usefixtures("quiet")
    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_a_task_just_claimed_is_not_reaped(self, db, monkeypatch, value):
        monkeypatch.setenv("HEARTBEAT_ACTIVE_REAP_HOURS", value)
        task = db.create_task("work in progress")
        db.claim_task(task["id"])
        _backdate(db, task["id"], "claimed_at", 1)
        heartbeat._reap_stale_active(db)
        assert db.get_task(task["id"])["status"] == "active"
