"""A digest item that failed and then arrived leaves nothing undelivered."""

import asyncio
import time

import pytest

import digest
import heartbeat
import telegram


@pytest.fixture()
def flush(monkeypatch, tmp_path, brain_db):
    """Flush the digest; ``failing`` texts are refused by Telegram."""
    monkeypatch.setenv("HEARTBEAT_DIGEST_STATE", str(tmp_path / "digest.json"))
    monkeypatch.setattr(
        digest, "_digest_state", {"lines": [], "last_flush": time.time()}
    )
    monkeypatch.setattr(telegram, "_alert_sink", brain_db.record_alert)
    sent: list[str] = []

    def run(failing: tuple[str, ...] = ()) -> list[str]:
        sent.clear()

        async def send(text):
            sent.append(text)
            return not any(f in text for f in failing)

        monkeypatch.setattr(telegram, "_send", send)
        asyncio.run(heartbeat._flush_digest([], [], 50.0))
        return list(sent)

    return run


def _undelivered(brain_db) -> list[str]:
    return [a["text"] for a in brain_db.list_alerts() if not a["delivered"]]


def test_first_item_retried_under_a_new_count(flush, brain_db):
    digest._digest_record("item A")
    assert flush(failing=("item",)) == [
        "Heartbeat digest (1 item this hour):\n\nitem A"
    ]
    assert _undelivered(brain_db) == ["item A"]
    digest._digest_record("item B")
    assert flush()[0] == "Heartbeat digest (2 items this hour):\n\nitem A"
    assert _undelivered(brain_db) == []


def test_later_item_that_comes_first_in_the_next_digest(flush, brain_db):
    digest._digest_record("item A")
    digest._digest_record("item B")
    flush(failing=("item B",))
    assert _undelivered(brain_db) == ["item B"]
    assert flush() == ["Heartbeat digest (1 item this hour):\n\nitem B"]
    assert _undelivered(brain_db) == []


def test_overflow_pointer_is_not_an_alert(flush, brain_db, monkeypatch):
    monkeypatch.setattr(digest, "HEARTBEAT_DIGEST_MAX_MESSAGES", 2)
    for name in ("item A", "item B", "item C"):
        digest._digest_record(name)
    assert "2 more items follow" in flush(failing=("item", "more"))[1]
    assert _undelivered(brain_db) == ["item A"]
