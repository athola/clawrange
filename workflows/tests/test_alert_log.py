"""The alert log (TR-030): every Telegram message is also recorded in the
brain's ``alerts`` table, so the Claude connector can show the same alerts.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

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


def test_notify_long_records_undelivered_when_a_chunk_failed(monkeypatch, log):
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
    assert log == [("other", "abc", False)]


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


def _age(brain_db, alert_id, iso):
    brain_db._conn.execute(
        "UPDATE alerts SET created_at=?, updated_at=? WHERE id=?",
        (iso, iso, alert_id),
    )
    brain_db._conn.commit()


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


def test_alert_text_is_capped(brain_db):
    brain_db.record_alert("pipeline", "x" * 50_000, True)
    [row] = brain_db.list_alerts()
    assert len(row["text"]) <= brain_db.ALERT_TEXT_MAX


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
    asyncio.run(sch.run_schedule_now(None, brain_db, "evening_pulse"))
    assert [r["source"] for r in brain_db.list_alerts()] == ["evening_pulse"]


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

    s = AsyncIOScheduler(timezone="UTC")
    sch.register_maintenance(s, brain_db)
    job = s.get_job("maintenance_prune_alerts")
    assert job is not None and "cron" in str(job.trigger)
    old = brain_db.record_alert("watchdog", "old", True)
    _age(brain_db, old, "2000-01-01T00:00:00+00:00")
    job.func(**job.kwargs)
    assert brain_db.list_alerts(hours=24 * 365 * 100) == []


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
    import llm_proxy

    asyncio.run(llm_proxy._balance_guard_alert(0.0))
    asyncio.run(llm_proxy._balance_guard_alert(0.0))  # debounced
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


def test_get_alerts_returns_the_log(client, brain_db):
    brain_db.record_alert("watchdog", "stalled", False)
    brain_db.record_alert("hot_pulse", "pick", True)
    body = client.get("/alerts", params={"hours": 24, "limit": 1}).json()
    # A capped list says how much it left out.
    assert (body["returned"], body["total"]) == (1, 2)
    assert body["alerts"][0]["text"] == "pick"
    only = client.get("/alerts", params={"source": "watchdog"}).json()
    assert [a["delivered"] for a in only["alerts"]] == [False]


def test_get_alerts_rejects_a_silly_window(client):
    assert client.get("/alerts", params={"hours": 0}).status_code == 422
    assert client.get("/alerts", params={"limit": 10_000}).status_code == 422


def test_get_alerts_needs_the_token(app, monkeypatch):
    from fastapi.testclient import TestClient

    import auth
    import llm_proxy

    app.dependency_overrides.pop(auth.require_token)
    monkeypatch.setattr(llm_proxy, "PROXY_AUTH_TOKEN", "t0ken-for-tests")
    c = TestClient(app)
    assert c.get("/alerts").status_code == 401
    ok = c.get("/alerts", headers={"Authorization": "Bearer t0ken-for-tests"})
    assert ok.status_code == 200


def test_tier_notify_records_as_tier(client, log, sent, monkeypatch):
    import llm_proxy

    monkeypatch.setattr(
        llm_proxy, "_check_openrouter_balance", AsyncMock(return_value=None)
    )
    assert client.post("/tier/notify").json()["sent"] is True
    assert [row[0] for row in log] == ["tier"]


# ─── homelab: the confirmation code stays on Telegram ───────────────


def test_a_homelab_confirmation_code_never_reaches_the_log(monkeypatch, log, sent):
    from datetime import UTC, datetime

    from homelab import service

    service.reset_actions()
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
    service.reset_actions()
