"""The alert log (TR-030): every message workflows sends to Telegram is also
recorded in the brain's ``alerts`` table, so the Claude connector can show
the same alerts.
"""

import asyncio
import importlib
import inspect
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import alert_catchup
import telegram


@pytest.fixture()
def sent(monkeypatch):
    """Telegram itself, faked: every text that would be sent, in order."""
    out: list[str] = []

    async def fake_send(text):
        out.append(text)
        return True

    monkeypatch.setattr(telegram, "_send", fake_send)
    return out


@pytest.fixture()
def log(monkeypatch):
    """The alert sink, faked: (source, text, delivered) per record."""
    out: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(telegram, "_alert_sink", lambda *row: out.append(row))
    return out


# ─── telegram: what gets recorded ───────────────────────────────────


def test_notify_records_what_it_sends(sent, log):
    assert asyncio.run(telegram.notify("disk full")) is True
    assert sent == ["disk full"]
    assert log == [("other", "disk full", True)]


def test_an_undelivered_message_is_still_recorded(monkeypatch, log):
    monkeypatch.setattr(telegram, "_send", AsyncMock(return_value=False))
    assert asyncio.run(telegram.notify("disk full")) is False
    assert log == [("other", "disk full", False)]


def test_alert_source_names_the_sender(sent, log):
    async def run():
        with telegram.alert_source("watchdog"):
            await telegram.notify("stalled")
        await telegram.notify("after")

    asyncio.run(run())
    assert [row[0] for row in log] == ["watchdog", "other"]


def test_notify_private_reaches_telegram_but_not_the_log(sent, log):
    assert asyncio.run(telegram.notify_private("code 123456")) is True
    assert sent == ["code 123456"]
    assert log == []


def test_private_block_covers_any_notify_inside_it(sent, log):
    async def run():
        with telegram.private():
            await telegram.notify("code 123456")
        await telegram.notify("after")

    asyncio.run(run())
    assert [row[1] for row in log] == ["after"]


def test_notify_long_records_the_whole_report_once(sent, log):
    report = "\n".join(f"line {i} " + "x" * 90 for i in range(100))
    sent_n, total = asyncio.run(telegram.notify_long(report, _sleep=AsyncMock()))
    assert total > 1 and sent_n == total
    assert log == [("other", report, True)]


def test_notify_long_records_the_parts_that_failed_on_their_own(monkeypatch, log):
    """The owner has the other parts, so the catch-up must quote the missing
    one, not the start of a report that arrived."""
    calls = {"n": 0}

    async def flaky(text):
        calls["n"] += 1
        return calls["n"] != 2  # the second chunk fails every retry

    monkeypatch.setattr(telegram, "_send", flaky)
    monkeypatch.setattr(telegram, "split_text", lambda t: ["a", "b", "c"])
    sent_n, total = asyncio.run(
        telegram.notify_long("abc", attempts=1, _sleep=AsyncMock())
    )
    assert (sent_n, total) == (2, 3)
    assert log == [("other", "a\nc", True), ("other", "(part 2 of 3) b", False)]


def test_notify_long_says_up_front_that_several_parts_are_missing(monkeypatch, log):
    """The catch-up quotes only the start of a row, so parts named further
    down would never reach the owner."""

    async def one_only(text):
        return text == "c"

    monkeypatch.setattr(telegram, "_send", one_only)
    monkeypatch.setattr(telegram, "split_text", lambda t: ["a" * 400, "b", "c", "d"])
    asyncio.run(telegram.notify_long("abcd", attempts=1, _sleep=AsyncMock()))
    source, text, delivered = log[1]
    assert not delivered
    assert text.startswith("(parts 1, 2 and 4 of 4 missing)\n(part 1 of 4) aaa")
    assert "(part 4 of 4) d" in text
    row = {"source": source, "text": text, "created_at": "2026-01-04T18:00:00+00:00"}
    assert "(parts 1, 2 and 4 of 4 missing)" in alert_catchup._line(row, "UTC")


def test_notify_long_records_a_report_that_never_left_once(monkeypatch, log):
    monkeypatch.setattr(telegram, "_send", AsyncMock(return_value=False))
    monkeypatch.setattr(telegram, "split_text", lambda t: ["a", "b"])
    asyncio.run(telegram.notify_long("ab", attempts=1, _sleep=AsyncMock()))
    assert log == [("other", "ab", False)]


def test_notify_long_inside_a_private_block_is_not_recorded(sent, log):
    async def run():
        with telegram.private():
            await telegram.notify_long("secret report", _sleep=AsyncMock())

    asyncio.run(run())
    assert sent == ["secret report"]
    assert log == []


def test_a_broken_sink_never_stops_the_alert(sent, monkeypatch):
    def broken(*row):
        raise RuntimeError("db locked")

    monkeypatch.setattr(telegram, "_alert_sink", broken)
    assert asyncio.run(telegram.notify("disk full")) is True
    assert sent == ["disk full"]


def test_without_a_sink_nothing_is_recorded(sent):
    assert telegram._alert_sink is None
    assert asyncio.run(telegram.notify("disk full")) is True


# ─── brain: the alerts table ────────────────────────────────────────


def _age(brain_db, alert_id, iso=None, *, created=None, updated=None):
    """Backdate a row. ``iso`` sets both columns; ``created`` and ``updated``
    set one each, so a test can tell which column the code reads."""
    created = created or iso
    updated = updated or iso
    if created:
        brain_db._conn.execute(
            "UPDATE alerts SET created_at=? WHERE id=?", (created, alert_id)
        )
    if updated:
        brain_db._conn.execute(
            "UPDATE alerts SET updated_at=? WHERE id=?", (updated, alert_id)
        )
    brain_db._conn.commit()


def _ago(**delta) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


def test_list_alerts_is_newest_first(brain_db):
    brain_db.record_alert("watchdog", "first", True)
    brain_db.record_alert("hot_pulse", "second", False)
    rows = brain_db.list_alerts()
    assert [(r["source"], r["text"], r["delivered"]) for r in rows] == [
        ("hot_pulse", "second", False),
        ("watchdog", "first", True),
    ]
    assert rows[0]["attempts"] == 1


def test_list_alerts_filters_by_source_and_limit(brain_db):
    for i in range(3):
        brain_db.record_alert("hot_pulse", f"pick {i}", True)
    brain_db.record_alert("watchdog", "stalled", True)
    assert [r["text"] for r in brain_db.list_alerts(source="hot_pulse", limit=2)] == [
        "pick 2",
        "pick 1",
    ]


def test_count_alerts_counts_the_whole_window(brain_db):
    for i in range(5):
        brain_db.record_alert("hot_pulse", f"pick {i}", True)
    brain_db.record_alert("watchdog", "stalled", True)
    old = brain_db.record_alert("watchdog", "last week", True)
    _age(brain_db, old, "2000-01-01T00:00:00+00:00")
    assert brain_db.count_alerts(hours=24) == 6
    assert brain_db.count_alerts(hours=24, source="hot_pulse") == 5


def test_list_alerts_keeps_to_the_window(brain_db):
    old = brain_db.record_alert("watchdog", "last week", True)
    _age(brain_db, old, "2000-01-01T00:00:00+00:00")
    brain_db.record_alert("watchdog", "today", True)
    assert [r["text"] for r in brain_db.list_alerts(hours=24)] == ["today"]


def test_a_retried_message_is_one_row(brain_db):
    """A send that failed and is retried with the same text (the watchdog's
    recovery notice, a buffered digest line) updates its row: one alert."""
    first = brain_db.record_alert("watchdog", "recovered", False)
    again = brain_db.record_alert("watchdog", "recovered", False)
    done = brain_db.record_alert("watchdog", "recovered", True)
    assert first == again == done
    [row] = brain_db.list_alerts()
    assert row["delivered"] is True and row["attempts"] == 3


def test_a_delivered_message_sent_again_is_a_new_row(brain_db):
    brain_db.record_alert("hot_pulse", "same text", True)
    brain_db.record_alert("hot_pulse", "same text", True)
    assert len(brain_db.list_alerts()) == 2


def test_alert_text_is_capped_and_marked(brain_db):
    brain_db.record_alert("pipeline", "x" * 50_000, True)
    [row] = brain_db.list_alerts()
    assert len(row["text"]) == brain_db.ALERT_TEXT_MAX
    assert row["text"].endswith(brain_db.ALERT_CUT_MARK)


def test_a_text_at_the_cap_is_kept_whole(brain_db):
    text = "y" * brain_db.ALERT_TEXT_MAX
    brain_db.record_alert("pipeline", text, True)
    assert brain_db.list_alerts()[0]["text"] == text


def test_two_cut_reports_with_the_same_start_stay_apart(brain_db):
    """Cut texts are compared after the cut, so they never merge."""
    start = "z" * brain_db.ALERT_TEXT_MAX
    brain_db.record_alert("pipeline", start + "report one", False)
    brain_db.record_alert("pipeline", start + "report two", False)
    assert [r["attempts"] for r in brain_db.list_alerts()] == [1, 1]


def test_a_retry_inside_the_window_joins_its_row(brain_db):
    first = brain_db.record_alert("watchdog", "recovered", False)
    _age(brain_db, first, _ago(hours=23))
    assert brain_db.record_alert("watchdog", "recovered", True) == first


def test_a_retry_after_the_window_is_a_new_row(brain_db):
    first = brain_db.record_alert("watchdog", "recovered", False)
    _age(brain_db, first, _ago(hours=25))
    assert brain_db.record_alert("watchdog", "recovered", True) != first
    assert brain_db.count_alerts(hours=48) == 2


def test_a_retried_alert_sorts_and_windows_by_last_attempt(brain_db):
    a = brain_db.record_alert("watchdog", "recovered", False)
    b = brain_db.record_alert("hot_pulse", "pick", True)
    _age(brain_db, a, created=_ago(days=40), updated=_ago(minutes=5))
    _age(brain_db, b, _ago(minutes=2))
    assert brain_db.record_alert("watchdog", "recovered", True) == a
    rows = brain_db.list_alerts(hours=24)
    # The retry is the newest event, though the row was created 40 days ago.
    assert [r["id"] for r in rows] == [a, b]
    assert rows[0]["created_at"] < rows[0]["updated_at"]
    assert rows[0]["attempts"] == 2
    assert brain_db.count_alerts(hours=24) == 2
    assert brain_db.prune_alerts(30) == 0


def test_equal_times_list_the_newer_row_first(brain_db):
    a = brain_db.record_alert("watchdog", "one", True)
    b = brain_db.record_alert("watchdog", "two", True)
    same = _ago(minutes=1)
    _age(brain_db, a, same)
    _age(brain_db, b, same)
    assert [r["id"] for r in brain_db.list_alerts()] == [b, a]


def test_prune_alerts_keeps_to_its_days(brain_db):
    kept = brain_db.record_alert("watchdog", "29 days", True)
    gone = brain_db.record_alert("watchdog", "31 days", True)
    _age(brain_db, kept, _ago(days=29))
    _age(brain_db, gone, _ago(days=31))
    assert brain_db.prune_alerts(30) == 1
    assert [r["text"] for r in brain_db.list_alerts(hours=24 * 60)] == ["29 days"]


def test_prune_alerts_drops_old_rows(brain_db):
    old = brain_db.record_alert("watchdog", "old", True)
    _age(brain_db, old, "2000-01-01T00:00:00+00:00")
    brain_db.record_alert("watchdog", "new", True)
    assert brain_db.prune_alerts(30) == 1
    assert [r["text"] for r in brain_db.list_alerts(hours=24 * 365 * 100)] == ["new"]


# ─── who is the sender ──────────────────────────────────────────────


def test_a_schedule_run_records_under_its_schedule_id(monkeypatch, brain_db, sent):
    import scheduler as sch

    async def gen(brain_db, schedule_id=None, **kw):
        await telegram.notify("pulse pick")

    monkeypatch.setitem(sch.GENERATORS, "fake_pulse", gen)
    monkeypatch.setattr(telegram, "_alert_sink", brain_db.record_alert)
    brain_db.upsert_schedule("evening_pulse", "Pulse", "fake_pulse", "0 9 * * *")
    asyncio.run(sch.run_schedule_now(brain_db, "evening_pulse"))
    assert [r["source"] for r in brain_db.list_alerts()] == ["evening_pulse"]


def test_run_generator_without_a_schedule_names_the_kind(monkeypatch, log, sent):
    import scheduler as sch

    async def gen(**kw):
        await telegram.notify("ran")

    monkeypatch.setitem(sch.GENERATORS, "fake_kind", gen)
    asyncio.run(sch.run_generator("fake_kind"))
    assert log == [("fake_kind", "ran", True)]


def test_a_catch_up_run_records_under_its_schedule_id(monkeypatch, brain_db, log, sent):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import scheduler as sch

    async def gen(brain_db, schedule_id=None, **kw):
        await telegram.notify("caught up")

    monkeypatch.setitem(sch.GENERATORS, "fake_pulse", gen)
    monkeypatch.setattr(sch, "catch_up_ids", lambda: {"morning"})
    brain_db.upsert_schedule("morning", "Morning", "fake_pulse", "* * * * *")
    s = AsyncIOScheduler(timezone="UTC")
    sch._queue_catch_ups(s, [brain_db.get_schedule("morning")], brain_db, "UTC")
    job = s.get_job("catchup_morning")
    assert job is not None
    asyncio.run(job.func(*job.args, **job.kwargs))
    assert log == [("morning", "caught up", True)]


def test_sched_run_of_a_bare_generator_records_under_its_name(
    monkeypatch, brain_db, log, sent
):
    import chat_commands
    import scheduler as sch

    async def gen(brain_db, **kw):
        await telegram.notify("scan done")

    monkeypatch.setitem(sch.GENERATORS, "fake_scan", gen)
    reply = asyncio.run(
        chat_commands._handle_sched_command(
            "run", "fake_scan", scheduler=None, brain_db=brain_db
        )
    )
    assert "Ran generator fake_scan" in reply
    assert log == [("fake_scan", "scan done", True)]


def test_a_cron_job_records_under_its_schedule_id(monkeypatch, brain_db, log, sent):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import scheduler as sch

    async def gen(brain_db, schedule_id=None, **kw):
        await telegram.notify("deals")

    monkeypatch.setitem(sch.GENERATORS, "fake_deals", gen)
    brain_db.upsert_schedule("deals", "Deals", "fake_deals", "0 9 * * *")
    s = AsyncIOScheduler(timezone="UTC")
    assert sch._register_job(s, brain_db.get_schedule("deals"), brain_db)
    job = s.get_job("marketing_deals")
    # /sched lists jobs by name: the wrapper must not rename them.
    assert job.name == "gen"
    asyncio.run(job.func(*job.args, **job.kwargs))
    assert log == [("deals", "deals", True)]


def test_maintenance_prunes_alerts_daily(brain_db):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import scheduler as sch

    assert sch.ALERT_MAX_AGE_DAYS == 30
    s = AsyncIOScheduler(timezone="UTC")
    sch.register_maintenance(s, brain_db)
    job = s.get_job("maintenance_prune_alerts")
    assert job is not None and "cron" in str(job.trigger)
    kept = brain_db.record_alert("watchdog", "29 days", True)
    gone = brain_db.record_alert("watchdog", "31 days", True)
    _age(brain_db, kept, _ago(days=29))
    _age(brain_db, gone, _ago(days=31))
    job.func(**job.kwargs)
    assert [r["text"] for r in brain_db.list_alerts(hours=24 * 60)] == ["29 days"]


def test_watchdog_alerts_record_as_watchdog(monkeypatch, log, sent):
    import watchdog

    async def check(**kw):
        await telegram.notify("stalled")

    monkeypatch.setattr(watchdog, "check", check)
    asyncio.run(watchdog.check_heartbeat())
    assert log == [("watchdog", "stalled", True)]


def test_digest_items_record_as_heartbeat(log, sent):
    import digest
    import heartbeat

    digest._digest_record("task 7 done")
    asyncio.run(heartbeat._flush_digest([], [], 50.0))
    assert log and {row[0] for row in log} == {"heartbeat"}
    assert any("task 7 done" in row[1] for row in log)


def test_balance_guard_records_as_balance_guard(log, sent):
    import llm

    asyncio.run(llm._balance_guard_alert(0.0))
    asyncio.run(llm._balance_guard_alert(0.0))  # debounced
    assert [row[0] for row in log] == ["balance-guard"]
    assert "Balance guard" in log[0][1]


# ─── the app: sink, route, startup ──────────────────────────────────


def test_the_app_records_alerts_while_it_serves(app, brain_db, sent):
    from fastapi.testclient import TestClient

    with TestClient(app):
        assert telegram._alert_sink is not None
        asyncio.run(telegram.notify("from a job"))
    # Shut down: a later app (or test) never writes into this brain.
    assert telegram._alert_sink is None
    assert "from a job" in [r["text"] for r in brain_db.list_alerts()]


def test_a_second_app_stopping_leaves_the_first_recording(tmp_path, sent):
    from fastapi.testclient import TestClient

    from app import create_app
    from brain_db import BrainDB

    first_db, second_db = (
        BrainDB(str(tmp_path / "a.db")),
        BrainDB(str(tmp_path / "b.db")),
    )
    first_db.init_db()
    second_db.init_db()
    with TestClient(create_app(first_db)):
        with TestClient(create_app(second_db)):
            pass
        asyncio.run(telegram.notify("still recorded"))
    assert "still recorded" in [r["text"] for r in first_db.list_alerts()]
    assert second_db.list_alerts() == []


def test_a_degraded_start_records_as_startup(app, brain_db, monkeypatch, sent):
    from fastapi.testclient import TestClient

    app_mod = importlib.import_module("app")

    def broken_profile(app_, brain_db_):
        app_.state.profile_error = "bad profile"

    monkeypatch.setattr(app_mod, "init_profile", broken_profile)
    with TestClient(app):
        pass
    rows = brain_db.list_alerts()
    assert [r["source"] for r in rows] == ["startup"]
    assert "bad profile" in rows[0]["text"]


def test_get_alerts_returns_the_log(client, brain_db):
    brain_db.record_alert("watchdog", "stalled", False)
    brain_db.record_alert("hot_pulse", "pick", True)
    body = client.get("/alerts", params={"hours": 24, "limit": 1}).json()
    # A capped list says how much it left out.
    assert (body["returned"], body["total"]) == (1, 2)
    assert body["alerts"][0]["text"] == "pick"
    only = client.get("/alerts", params={"source": "watchdog"}).json()
    assert [a["delivered"] for a in only["alerts"]] == [False]


def test_get_alerts_reads_its_window_and_source(client, brain_db):
    old = brain_db.record_alert("watchdog", "two days ago", True)
    _age(brain_db, old, _ago(hours=48))
    brain_db.record_alert("watchdog", "stalled", True)
    brain_db.record_alert("hot_pulse", "pick", True)

    every = client.get("/alerts", params={"source": ""}).json()
    assert (every["returned"], every["total"], every["hours"]) == (2, 2, 24)
    one = client.get("/alerts", params={"source": "watchdog"}).json()
    assert (one["returned"], one["total"]) == (1, 1)
    wide = client.get("/alerts", params={"hours": 72, "source": "watchdog"}).json()
    assert (wide["total"], wide["hours"]) == (2, 72)
    assert [a["text"] for a in wide["alerts"]] == ["stalled", "two days ago"]


def test_get_alerts_counts_the_undelivered(client, brain_db):
    brain_db.record_alert("watchdog", "stalled", False)
    brain_db.record_alert("watchdog", "recovered", True)
    brain_db.record_alert("hot_pulse", "pick", False)
    old = brain_db.record_alert("hot_pulse", "old miss", False)
    _age(brain_db, old, _ago(hours=48))
    body = client.get("/alerts", params={"limit": 1}).json()
    assert (body["returned"], body["total"], body["undelivered"]) == (1, 3, 2)
    assert client.get("/alerts", params={"hours": 72}).json()["undelivered"] == 3
    assert client.get("/alerts", params={"hours": 1}).json()["undelivered"] == 2
    one = client.get("/alerts", params={"source": "watchdog"}).json()
    assert one["undelivered"] == 1


def test_get_alerts_counts_older_undelivered_over_their_own_window(client, brain_db):
    """An alert Telegram never took stays unseen after a day (review S3)."""
    brain_db.record_alert("watchdog", "recovered", True)
    old = brain_db.record_alert("hot_pulse", "overnight miss", False)
    first_try = _ago(hours=30)
    _age(brain_db, old, created=first_try, updated=_ago(hours=29))
    stale = brain_db.record_alert("hot_pulse", "last month", False)
    _age(brain_db, stale, _ago(days=8))
    body = client.get("/alerts", params={"hours": 24, "undelivered_hours": 168}).json()
    assert (body["total"], body["undelivered"]) == (1, 1)
    assert body["undelivered_hours"] == 168
    assert body["oldest_undelivered_at"] == first_try
    plain = client.get("/alerts", params={"hours": 24}).json()
    assert (plain["undelivered"], plain["undelivered_hours"]) == (0, 24)
    assert plain["oldest_undelivered_at"] is None


def test_get_alerts_bounds_the_undelivered_window(client):
    for bad in (0, 721):
        r = client.get("/alerts", params={"undelivered_hours": bad})
        assert r.status_code == 422
    assert client.get("/alerts", params={"undelivered_hours": 720}).status_code == 200


def test_count_alerts_filters_by_delivery(brain_db):
    brain_db.record_alert("watchdog", "stalled", False)
    brain_db.record_alert("watchdog", "recovered", True)
    assert brain_db.count_alerts(delivered=False) == 1
    assert brain_db.count_alerts(delivered=True) == 1
    assert brain_db.count_alerts() == 2


def test_oldest_undelivered_is_the_first_attempt(brain_db):
    assert brain_db.oldest_undelivered(hours=24) is None
    a = brain_db.record_alert("watchdog", "stalled", False)
    _age(brain_db, a, created=_ago(hours=5), updated=_ago(hours=1))
    b = brain_db.record_alert("hot_pulse", "pick", False)
    _age(brain_db, b, _ago(hours=3))
    brain_db.record_alert("tier", "ok", True)
    first = brain_db._conn.execute(
        "SELECT created_at FROM alerts WHERE id=?", (a,)
    ).fetchone()[0]
    assert brain_db.oldest_undelivered(hours=24) == first
    assert brain_db.oldest_undelivered(hours=24, source="hot_pulse") != first


def test_get_alerts_matches_a_long_schedule_id(client, brain_db):
    """Schedule ids have no length limit, so neither does the filter."""
    long_id = "s" * 100
    brain_db.record_alert(long_id, "report", True)
    assert client.get("/alerts", params={"source": long_id}).json()["total"] == 1


def test_get_alerts_rejects_a_silly_window(client):
    assert client.get("/alerts", params={"hours": 0}).status_code == 422
    assert client.get("/alerts", params={"hours": 721}).status_code == 422
    assert client.get("/alerts", params={"hours": 720}).status_code == 200
    assert client.get("/alerts", params={"limit": 10_000}).status_code == 422


def test_get_alerts_needs_the_token(app, monkeypatch):
    from fastapi.testclient import TestClient

    import auth

    app.dependency_overrides.pop(auth.require_token)
    monkeypatch.setattr(auth, "PROXY_AUTH_TOKEN", "t0ken-for-tests")
    c = TestClient(app)
    assert c.get("/alerts").status_code == 401
    ok = c.get("/alerts", headers={"Authorization": "Bearer t0ken-for-tests"})
    assert ok.status_code == 200


def test_tier_notify_records_as_tier(client, log, sent, monkeypatch):
    import llm

    monkeypatch.setattr(llm, "_check_openrouter_balance", AsyncMock(return_value=None))
    assert client.post("/tier/notify").json()["sent"] is True
    # Logged as it reads, without the Markdown escapes of the send.
    assert "claude_bridge.py" in log[0][1]
    assert [row[0] for row in log] == ["tier"]


# ─── homelab: the confirmation code stays on Telegram ───────────────


def test_a_homelab_confirmation_code_never_reaches_the_log(monkeypatch, log, sent):
    from homelab import service

    cfg = AsyncMock()
    cfg.configured = {"ha"}
    monkeypatch.setattr(service, "authorize", lambda rules, svc, ent: None)
    monkeypatch.setattr(
        service.sources,
        "fetch_ha_states",
        AsyncMock(return_value=[type("E", (), {"entity_id": "light.porch"})()]),
    )
    # The caller passes plain notify: request_action keeps the code private
    # itself, whatever notifier it is handed.
    reply = asyncio.run(
        service.request_action(
            cfg, "light.turn_on", "light.porch", datetime.now(UTC), telegram.notify
        )
    )
    assert "sent to Telegram" in reply
    assert len(sent) == 1 and "/home confirm" in sent[0]
    assert log == []


def test_request_action_defaults_to_the_private_notifier():
    from homelab import service

    default = inspect.signature(service.request_action).parameters["notify"].default
    assert default is telegram.notify_private


def _home(monkeypatch, cmd, **fakes):
    """Run a /home command with a configured homelab and faked service calls."""
    import chat_commands

    monkeypatch.setattr(
        chat_commands.HomelabConfig,
        "from_profile",
        lambda profile: SimpleNamespace(configured={"ha"}),
    )
    for name, fake in fakes.items():
        monkeypatch.setattr(chat_commands.homelab_service, name, fake)
    return asyncio.run(
        chat_commands._handle_home_command(cmd, brain_db=None, profile=object())
    )


def test_home_do_hands_the_service_the_private_notifier(monkeypatch, log, sent):
    async def request_action(cfg, svc, ent, now, notify):
        await notify("Confirm: reply /home confirm 123456")
        return "sent"

    assert (
        _home(
            monkeypatch,
            ("do", "light.turn_on", "light.porch"),
            request_action=request_action,
        )
        == "sent"
    )
    assert sent and log == []


def test_the_homelab_watch_route_records_as_homelab_watch(
    monkeypatch, brain_db, log, sent
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import homelab_api

    async def run_watch(db, cfg, notify):
        await notify("new device on the network")
        return {"alerts": 1}

    monkeypatch.setattr(
        homelab_api.HomelabConfig, "from_profile", lambda p: SimpleNamespace()
    )
    monkeypatch.setattr(homelab_api, "warn_incomplete", lambda cfg: None)
    monkeypatch.setattr(homelab_api.service, "run_watch", run_watch)
    api = FastAPI()
    api.state.brain_db = brain_db
    api.include_router(homelab_api.create_homelab_router(object()))
    assert TestClient(api).post("/homelab/watch").json() == {"alerts": 1}
    assert log == [("homelab_watch", "new device on the network", True)]
