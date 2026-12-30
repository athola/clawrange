"""The watchdog's active window: findings left open by the PR #69 review."""

import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

import watchdog

# ─── the watchdog window ──────────────────────────────────────────


class TestWatchdogWindow:
    @pytest.mark.parametrize(
        ("raw", "window"),
        [("8-20", (8, 20)), (" 20 - 8 ", (20, 8)), ("0-24", (0, 24))],
    )
    def test_valid_windows(self, raw, window):
        assert watchdog._parse_window(raw) == window

    @pytest.mark.parametrize(
        "raw",
        ["", "8", "8-", "8:00-20:00", "8-20-22", "nine-five", "24-8", "8-25", "-1-8"],
    )
    def test_malformed_windows_are_refused(self, raw):
        assert watchdog._parse_window(raw) is None

    def test_malformed_setting_boots_on_the_default_and_is_logged(
        self, monkeypatch, caplog
    ):
        monkeypatch.setenv("HEARTBEAT_WATCH_ACTIVE", "8am-8pm")
        assert watchdog._active_window() == watchdog.DEFAULT_WINDOW
        watchdog.register(MagicMock())
        assert "HEARTBEAT_WATCH_ACTIVE='8am-8pm'" in caplog.text


class TestOvernightWindow:
    TZ = ZoneInfo("America/Chicago")

    @pytest.fixture(autouse=True)
    def _overnight(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HEARTBEAT_WATCH_TZ", "America/Chicago")
        monkeypatch.setenv("HEARTBEAT_WATCH_ACTIVE", "20-8")
        monkeypatch.setenv("HEARTBEAT_WATCH_STATE", str(tmp_path / "watchdog.json"))
        monkeypatch.setenv("HEARTBEAT_SEEN_PATH", str(tmp_path / "seen.json"))
        self.seen = tmp_path / "seen.json"

    def _check(self, now: datetime, seen: datetime):
        self.seen.write_text(json.dumps({"ts": seen.timestamp()}))
        notify = AsyncMock(return_value=True)
        action = asyncio.run(
            watchdog.check(now_ts=now.timestamp(), now_dt=now, notify=notify)
        )
        return action, notify

    def test_stall_after_midnight_is_reported(self):
        action, notify = self._check(
            datetime(2026, 1, 16, 2, 0, tzinfo=self.TZ),
            datetime(2026, 1, 16, 1, 20, tzinfo=self.TZ),
        )
        assert action == "alerted"
        assert "no heartbeat for 40m" in notify.await_args.args[0]

    def test_silence_counts_from_yesterdays_opening(self):
        action, notify = self._check(
            datetime(2026, 1, 16, 2, 0, tzinfo=self.TZ),
            datetime(2026, 1, 15, 7, 50, tzinfo=self.TZ),
        )
        assert action == "alerted"
        assert "no heartbeat for 360m" in notify.await_args.args[0]

    def test_grace_right_after_the_evening_opening(self):
        action, _ = self._check(
            datetime(2026, 1, 15, 20, 5, tzinfo=self.TZ),
            datetime(2026, 1, 15, 7, 50, tzinfo=self.TZ),
        )
        assert action is None
