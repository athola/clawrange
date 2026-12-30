"""The digest buffer: what it keeps, plans and sends."""

import json
import time
from unittest.mock import AsyncMock, patch

import digest
import heartbeat
import telegram
from tests.helpers import AUTH_HEADER, FAKE_ENV, HEARTBEAT_BODY, reset_state


def _take_digest(proxy, *args, **kwargs):
    """Drain the digest the way the heartbeat does (take_ex + commit),
    treating every message as delivered."""
    messages, summary, owners, lines = proxy._digest_take_ex(*args, **kwargs)
    proxy._digest_commit(lines, owners, set())
    return messages, summary


def _plan_messages(proxy, lines):
    """One Telegram message per buffered item (the digest plan's messages)."""
    return proxy._digest_plan(lines)[0]


class TestDigestPersistence:
    """The heartbeat digest is the only path to Telegram, so its clock and
    buffer must survive a process restart.

    Before this, ``_digest_state`` was built at import with
    ``time.monotonic()``. Every container recreate or ``uvicorn --reload``
    reset the clock to zero and dropped the buffer, so a process restarting
    more often than HEARTBEAT_DIGEST_INTERVAL never reported at all.
    """

    def _fresh(self, monkeypatch, tmp_path):
        state_file = tmp_path / "digest.json"
        monkeypatch.setenv("HEARTBEAT_DIGEST_STATE", str(state_file))
        monkeypatch.setattr(digest, "_digest_state", {"lines": [], "last_flush": None})
        return digest, state_file

    def test_buffered_lines_survive_restart(self, monkeypatch, tmp_path):
        proxy, state_file = self._fresh(monkeypatch, tmp_path)
        proxy._digest_record("Created #1 [P3] investigate tier recovery")
        proxy._digest_record("[SYSTEM] #2: low balance")

        # Simulate the re-import that a restart or --reload performs.
        monkeypatch.setattr(proxy, "_digest_state", {"lines": [], "last_flush": None})
        proxy._digest_load()

        assert proxy._digest_state["lines"] == [
            "Created #1 [P3] investigate tier recovery",
            "[SYSTEM] #2: low balance",
        ]

    def test_clock_survives_restart(self, monkeypatch, tmp_path):
        proxy, _ = self._fresh(monkeypatch, tmp_path)
        now = time.time()
        proxy._digest_record("something")
        _take_digest(proxy, now, None, [])

        monkeypatch.setattr(proxy, "_digest_state", {"lines": [], "last_flush": None})
        # A restart one second later must NOT reset the hour.
        assert proxy._digest_due(now + 1) is False

    def test_a_flush_time_ahead_of_the_clock_is_due(self, monkeypatch, tmp_path):
        """Saved while the clock ran ahead, it would hold the digest until the
        real time caught up."""
        proxy, state_file = self._fresh(monkeypatch, tmp_path)
        now = time.time()
        state_file.write_text(json.dumps({"lines": ["x"], "last_flush": now + 86400}))
        assert proxy._digest_due(now) is True

    def test_due_immediately_when_no_state_file(self, monkeypatch, tmp_path):
        proxy, _ = self._fresh(monkeypatch, tmp_path)
        # A fresh deploy must not cost a silent hour.
        assert proxy._digest_due(time.time()) is True

    def test_corrupt_state_file_does_not_raise(self, monkeypatch, tmp_path):
        proxy, state_file = self._fresh(monkeypatch, tmp_path)
        state_file.write_text("{not json")
        proxy._digest_load()
        assert proxy._digest_state["lines"] == []

    def test_digest_caps_at_telegram_limit(self, monkeypatch, tmp_path):
        proxy, _ = self._fresh(monkeypatch, tmp_path)
        # 40 lines x ~550 chars is far past Telegram's 4096-char sendMessage
        # limit. Items must never be dropped to fit: each gets its own
        # message, and the relayed summary keeps the actionable footer.
        for i in range(40):
            proxy._digest_record(f"[SYSTEM] #{i}: " + "x" * 540)

        messages, summary = _take_digest(proxy, time.time(), 28.65, [])

        assert messages
        assert all(len(m) <= telegram.MAX_CHARS for m in messages)
        # The overflow pointer names what was deferred — nothing silently lost.
        assert "more item" in messages[-1]
        # The balance footer must survive — it is the actionable bit.
        assert "$28.65" in summary


class TestDigestMultiMessageFlush:
    """The digest rode the heartbeat response, which OpenClaw relays as a
    single Telegram message — so a busy hour truncated results to 500 chars
    and dropped whole items to fit 4096.

    The flush now sends one message per item straight to Telegram and leaves
    the heartbeat response as a short closing summary. Long items chunk
    across messages instead of being clipped; a runaway hour caps the direct
    sends (Telegram rate-limits bots to ~20 messages/minute per chat).
    """

    def _fresh(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HEARTBEAT_DIGEST_STATE", str(tmp_path / "digest.json"))
        monkeypatch.setattr(digest, "_digest_state", {"lines": [], "last_flush": None})
        return digest

    def test_one_message_per_item_with_header_on_first(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)
        proxy._digest_record("[SYSTEM] #1: first")
        proxy._digest_record("[SYSTEM] #2: second")

        messages, summary = _take_digest(proxy, time.time(), 28.65, [])

        assert messages == [
            "Heartbeat digest (2 items this hour):\n\n[SYSTEM] #1: first",
            "[SYSTEM] #2: second",
        ]
        assert all(len(m) <= telegram.MAX_CHARS for m in messages)
        # The relayed summary carries the actionable footer.
        assert "2 item(s) this hour" in summary
        assert "$28.65" in summary

    def test_single_item_uses_singular_header(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)
        proxy._digest_record("[SYSTEM] #1: only")

        messages, summary = _take_digest(proxy, time.time(), None, [])

        assert messages[0].startswith("Heartbeat digest (1 item this hour):")
        assert "1 item(s) this hour" in summary

    def test_oversized_item_chunks_instead_of_dropping(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)
        # No sentence or word boundaries: forces hard cuts at the limit.
        proxy._digest_record("[SYSTEM] #1: " + "x" * 9000 + " TAIL-SENTINEL")

        messages, _ = _take_digest(proxy, time.time(), None, [])

        assert len(messages) >= 3
        assert all(len(m) <= telegram.MAX_CHARS for m in messages)
        # The tail survives — the old single-message format dropped it.
        assert messages[-1].endswith("TAIL-SENTINEL")
        # Continuations are marked so the burst reads as one item.
        assert all(m.startswith("…") for m in messages[1:])

    def test_runaway_hour_caps_direct_messages(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)
        for i in range(30):
            proxy._digest_record(f"[SYSTEM] #{i}: item")

        messages, summary = _take_digest(proxy, time.time(), None, [])

        # 19 item messages + 1 pointer = the 20-send cap, pointer names the 11
        # deferred items — nothing silently lost.
        assert len(messages) == proxy.HEARTBEAT_DIGEST_MAX_MESSAGES
        assert "11 more item" in messages[-1]
        assert "30 item(s) this hour" in summary

    def test_silent_hour_with_no_footer_stays_silent(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)

        messages, summary = _take_digest(proxy, time.time(), None, [])

        assert messages == []
        assert summary == ""

    def test_waiting_questions_surface_without_items(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)

        messages, summary = _take_digest(
            proxy, time.time(), None, [], waiting=["Waiting on you: #12 — domain?"]
        )

        assert messages == []
        assert "nothing new this hour" in summary
        assert "domain?" in summary


class TestDigestTakeWaiting:
    """The digest must be non-empty when the only content is unanswered
    questions — that is exactly the silence that looked like breakage."""

    def _fresh(self, monkeypatch, tmp_path):
        state_file = tmp_path / "digest.json"
        monkeypatch.setenv("HEARTBEAT_DIGEST_STATE", str(state_file))
        monkeypatch.setattr(digest, "_digest_state", {"lines": [], "last_flush": None})
        return digest

    def test_waiting_only_makes_digest_nonempty(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)
        messages, summary = _take_digest(
            proxy, time.time(), 28.64, [], waiting=["Waiting on you: #abc focus areas"]
        )
        assert messages == []
        assert summary != ""
        assert "nothing new" in summary
        assert "#abc" in summary
        assert "$28.64" in summary

    def test_waiting_appended_after_buffered_lines(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)
        proxy._digest_record("[SYSTEM] #1: did a thing")
        messages, summary = _take_digest(
            proxy, time.time(), None, [], waiting=["Waiting on you: #abc focus areas"]
        )
        assert any("did a thing" in m for m in messages)
        assert "#abc" in summary

    def test_empty_and_no_waiting_stays_silent(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)
        assert _take_digest(proxy, time.time(), None, []) == ([], "")

    def test_digest_header_pluralizes(self, monkeypatch, tmp_path):
        proxy = self._fresh(monkeypatch, tmp_path)
        messages = _plan_messages(proxy, ["[SYSTEM] #1: did a thing"])
        assert "1 item this hour" in messages[0]
        assert "item(s)" not in messages[0]
        messages = _plan_messages(proxy, ["a", "b"])
        assert "2 items this hour" in messages[0]


class TestClipResult:
    def test_short_result_unchanged(self):

        assert digest._clip_result("done") == "done"

    def test_long_result_clips_at_sentence_boundary(self):

        long = "word " * 80 + "Final sentence. " + "word " * 60
        clipped = digest._clip_result(long, limit=500)
        assert len(clipped) <= 500
        assert clipped.endswith("…")
        # The last whole sentence inside the budget survives.
        assert clipped.rstrip("…").endswith("Final sentence.")

    def test_early_sentence_mark_prefers_word_boundary(self):
        """A lone terminator near the start must not waste the budget."""

        long = "No. " + "word " * 120
        clipped = digest._clip_result(long, limit=500)
        assert len(clipped) > 100
        assert clipped.endswith("…")
        assert "word" in clipped

    def test_no_sentence_mark_falls_back_to_word_boundary(self):

        long = " ".join(f"w{i}" for i in range(200))
        clipped = digest._clip_result(long, limit=500)
        assert len(clipped) <= 500
        assert clipped.endswith("…")
        head = clipped.rstrip("…")
        # The clipped head is a prefix of the original at a word break.
        assert long.startswith(head)
        assert long[len(head) : len(head) + 1] == " "


@patch.dict("os.environ", FAKE_ENV)
@patch("auth.PROXY_AUTH_TOKEN", "test-token")
class TestDigestNotLostOnFailure:
    def setup_method(self):
        reset_state()
        for key in ("stale_tasks", "llm_thinking"):
            heartbeat._proactive_state[key] = time.monotonic()
        digest._digest_state["last_flush"] = 0.0

    def _beat(self, *, client):
        return client.post(
            "/v1/chat/completions",
            json=HEARTBEAT_BODY,
            headers=AUTH_HEADER,
        )

    def test_failed_send_rebuffers_line(self, client):
        digest._digest_record("[SYSTEM] #1: important")
        with patch("telegram.notify", AsyncMock(return_value=False)):
            assert self._beat(client=client).status_code == 200
        assert digest._digest_state["lines"] == ["[SYSTEM] #1: important"]

    def test_successful_send_clears_buffer(self, client):
        digest._digest_record("[SYSTEM] #1: important")
        with patch("telegram.notify", AsyncMock(return_value=True)):
            self._beat(client=client)
        assert digest._digest_state["lines"] == []

    def test_overflow_items_carry_over(self, client):
        for i in range(30):
            digest._digest_record(f"[SYSTEM] #{i}: item")
        with patch("telegram.notify", AsyncMock(return_value=True)):
            self._beat(client=client)
        assert len(digest._digest_state["lines"]) == 11
        assert digest._digest_state["lines"][0] == "[SYSTEM] #19: item"


class TestDigestContinuationPrefix:
    def test_exactly_one_prefix_per_continuation(self):
        messages = _plan_messages(digest, ["[SYSTEM] #1: " + "x" * 9000])
        assert len(messages) >= 3
        assert not messages[0].startswith("…")
        for m in messages[1:]:
            assert m.startswith("… ")
            assert not m.startswith("… …")

    def test_split_parts_not_double_prefixed(self):
        text = ("word " * 2000).strip()
        parts = telegram.split_sentences(text, limit=500)
        assert all(not p.startswith("… …") for p in parts)
