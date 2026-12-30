"""Tests for the ClawRange workflow service."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import llm
from brain_db import BrainDB
from chat_commands import _extract_task_command
from errors import UpstreamError
from persona_api import create_persona_router
from research import Finding
from tenant_profile import Profile


class TestHealthz:
    def test_returns_ok(self, client):
        r = client.get("/healthz")
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "ok"
        assert "brain" in data
        assert data["brain"]["db"] == "ok"
        assert data["brain"]["pages"] == 0
        assert "embeddings" in data["brain"]


class TestWebhook:
    def test_echo_contains_received(self, client):
        r = client.post("/webhook/test", json={"message": "ping"})
        assert r.status_code == 200
        assert "received" in r.json()["message"]

    def test_echo_returns_keys(self, client):
        r = client.post("/webhook/test", json={"a": 1, "b": 2})
        assert set(r.json()["payloadKeys"]) == {"a", "b"}

    def test_empty_payload(self, client):
        r = client.post("/webhook/test", json={})
        assert "empty payload" in r.json()["message"]


# ─── Tier Status ─────────────────────────────────────────────────


class TestTierStatus:
    """GIVEN the /tier endpoint
    WHEN queried
    THEN it returns tier list with status markers and balance info."""

    @patch(
        "llm._check_openrouter_balance",
        new_callable=AsyncMock,
        return_value=12.50,
    )
    @patch("llm._last_tier_used", "claude-sub")
    def test_returns_tier_list(self, _mock_balance, monkeypatch, client):
        # /tier renders llm.describe_balance(), which reads the cache
        # the (mocked) balance check would have filled.
        monkeypatch.setenv("OPENROUTER_API_KEY", "k")
        monkeypatch.setitem(llm._balance_cache, "remaining", 12.50)
        r = client.get("/tier")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data["tiers"], list)
        assert len(data["tiers"]) >= 2
        assert data["last_used"] == "claude-sub"
        assert data["balance_remaining"] == "$12.50"
        assert data["paid_auto_fallback"] == "off"
        # Each tier has name, status, description
        for tier in data["tiers"]:
            assert "name" in tier
            assert "status" in tier
            assert "description" in tier

    @patch("llm._check_openrouter_balance", new_callable=AsyncMock, return_value=None)
    @patch("llm._last_tier_used", None)
    def test_handles_unconfigured_balance(self, _mock_balance, client):
        r = client.get("/tier")
        data = r.json()
        assert data["balance_remaining"] == "not configured"
        assert data["last_used"] == "none"

    @patch("llm._check_openrouter_balance", new_callable=AsyncMock, return_value=5.0)
    @patch("llm._last_tier_used", None)
    def test_tripped_tier_shows_tripped(self, _mock_balance, client):
        # Trip the circuit breaker for a tier
        llm._circuit_state["openrouter-free"] = {
            "failures": llm.CIRCUIT_FAILURE_THRESHOLD,
            "last_failure": __import__("time").monotonic(),
        }
        try:
            r = client.get("/tier")
            tiers = {t["name"]: t["status"] for t in r.json()["tiers"]}
            assert tiers.get("openrouter-free") == "TRIPPED"
        finally:
            llm._circuit_state.clear()


# ─── Tier Notify ─────────────────────────────────────────────────


class TestTierNotify:
    """GIVEN the /tier/notify endpoint
    WHEN called
    THEN it formats a status message and sends it via Telegram."""

    @patch("app.notify", new_callable=AsyncMock, return_value=True)
    @patch("llm._check_openrouter_balance", new_callable=AsyncMock, return_value=8.00)
    @patch("llm._last_tier_used", "claude-sub")
    def test_sends_notification(self, _mock_balance, mock_notify, client):
        r = client.post("/tier/notify")
        assert r.status_code == 200
        data = r.json()
        assert data["sent"] is True
        assert "Tier Status" in data["message"]
        assert "claude-sub" in data["message"]
        mock_notify.assert_called_once()

    @patch("app.notify", new_callable=AsyncMock, return_value=False)
    @patch("llm._check_openrouter_balance", new_callable=AsyncMock, return_value=None)
    @patch("llm._last_tier_used", None)
    def test_reports_failure_when_telegram_down(
        self, _mock_balance, mock_notify, client
    ):
        r = client.post("/tier/notify")
        data = r.json()
        assert data["sent"] is False
        assert "not configured" in data["message"]


# ─── Task Queue (Persistent Backend) ──────────────────────────────


class TestTaskQueue:
    """GIVEN the /task endpoints backed by SQLite
    WHEN tasks are created, listed, claimed, completed, and cancelled
    THEN the queue manages state transitions correctly with persistence."""

    def test_create_task(self, client):
        r = client.post("/task", json={"description": "check z.ai models"})
        assert r.status_code == 200
        task = r.json()
        assert task["status"] == "pending"
        assert task["description"] == "check z.ai models"
        assert task["priority"] == 3
        assert task["id"]

    def test_list_empty_queue(self, client):
        r = client.get("/task")
        assert r.json() == {"tasks": [], "total": 0}

    def test_list_with_filter(self, client):
        client.post("/task", json={"description": "task a"})
        client.post("/task", json={"description": "task b"})
        r = client.get("/task?status=pending")
        assert r.json()["total"] == 2
        r = client.get("/task?status=completed")
        assert r.json()["total"] == 0

    def test_get_task_by_id(self, client):
        task = client.post("/task", json={"description": "lookup"}).json()
        r = client.get(f"/task/{task['id']}")
        assert r.status_code == 200
        assert r.json()["description"] == "lookup"

    def test_get_nonexistent_task(self, client):
        r = client.get("/task/nope")
        assert r.status_code == 404

    def test_claim_task(self, client):
        task = client.post("/task", json={"description": "work"}).json()
        r = client.post(f"/task/{task['id']}/claim")
        assert r.status_code == 200
        assert r.json()["status"] == "active"

    def test_claim_non_pending_task_fails(self, client):
        task = client.post("/task", json={"description": "work"}).json()
        client.post(f"/task/{task['id']}/claim")
        r = client.post(f"/task/{task['id']}/claim")
        assert r.status_code == 409

    def test_complete_task_with_result(self, client):
        task = client.post("/task", json={"description": "research"}).json()
        client.post(f"/task/{task['id']}/claim")
        r = client.post(
            f"/task/{task['id']}/result",
            json={"result": "found 3 new models", "status": "completed"},
        )
        assert r.status_code == 200
        assert r.json()["status"] == "completed"
        assert r.json()["result"] == "found 3 new models"
        assert r.json()["completed_at"] is not None

    def test_fail_task(self, client):
        task = client.post("/task", json={"description": "impossible"}).json()
        client.post(f"/task/{task['id']}/claim")
        r = client.post(
            f"/task/{task['id']}/result",
            json={"result": "tools insufficient", "status": "failed"},
        )
        assert r.json()["status"] == "failed"

    def test_cancel_task(self, client):
        task = client.post("/task", json={"description": "nevermind"}).json()
        r = client.delete(f"/task/{task['id']}")
        assert r.status_code == 200
        assert r.json()["status"] == "cancelled"

    def test_cancel_completed_task_fails(self, client):
        task = client.post("/task", json={"description": "done"}).json()
        client.post(f"/task/{task['id']}/claim")
        client.post(
            f"/task/{task['id']}/result",
            json={"result": "done", "status": "completed"},
        )
        r = client.delete(f"/task/{task['id']}")
        assert r.status_code == 409

    def test_priority_ordering(self, client):
        client.post("/task", json={"description": "low", "priority": 5})
        client.post("/task", json={"description": "urgent", "priority": 1})
        client.post("/task", json={"description": "normal", "priority": 3})
        tasks = client.get("/task").json()["tasks"]
        descriptions = [t["description"] for t in tasks]
        assert descriptions == ["urgent", "normal", "low"]

    def test_priority_out_of_range_is_refused(self, client):
        r = client.post("/task", json={"description": "x", "priority": 99})
        assert r.status_code == 422
        assert client.get("/task").json()["total"] == 0


# ─── Task Command Interception ───────────────────────────────────


class TestTaskCommandDetection:
    """GIVEN the _extract_task_command parser
    WHEN various !task commands are sent
    THEN it correctly classifies them."""

    def test_create_task(self):
        result = _extract_task_command("!task check z.ai for new models")
        assert result == {"type": "create", "description": "check z.ai for new models"}

    def test_list_tasks(self):
        assert _extract_task_command("!tasks")["type"] == "list"
        assert _extract_task_command("/tasks")["type"] == "list"
        assert _extract_task_command("!task")["type"] == "list"
        assert _extract_task_command("!task list")["type"] == "list"

    def test_cancel_task(self):
        result = _extract_task_command("!task cancel abc123")
        assert result == {"type": "action", "action": "cancel", "args": "abc123"}

    def test_priority_task(self):
        result = _extract_task_command("!task priority abc123 1")
        assert result == {"type": "action", "action": "priority", "args": "abc123 1"}

    def test_non_task_message(self):
        assert _extract_task_command("hello world") is None
        assert _extract_task_command("what tasks do I have") is None


# ─── Research Endpoints ──────────────────────────────────────────


class TestResearchEndpoint:
    """End-to-end tests for /research and /research/sessions."""

    def test_post_research_persists_session(self, monkeypatch, client):
        async def fake_orch(topic, channels=None, **kwargs):
            return {
                "topic": topic,
                "channels": ["discourse", "code"],
                "findings": [
                    {
                        **Finding(
                            "reddit",
                            "discourse",
                            "Hit 1",
                            "https://r/1",
                            0.6,
                            "summary",
                            metadata={"score": 80},
                        ).to_dict(),
                        "confidence": "low",
                    }
                ],
                "errors": {},
                "total": 1,
            }

        monkeypatch.setattr("research.orchestrate_research", fake_orch)

        r = client.post("/research", json={"topic": "agent platforms"})
        assert r.status_code == 200
        body = r.json()
        assert body["topic"] == "agent platforms"
        assert body["total"] == 1
        assert "session_id" in body

        session_id = body["session_id"]
        listed = client.get("/research/sessions").json()
        assert listed["total"] >= 1
        ids = [s["id"] for s in listed["sessions"]]
        assert session_id in ids

        detail = client.get(f"/research/sessions/{session_id}").json()
        assert detail["topic"] == "agent platforms"
        assert detail["status"] == "complete"
        assert detail["finding_count"] == 1
        assert detail["findings"][0]["title"] == "Hit 1"
        assert detail["findings"][0]["metadata"]["score"] == 80

    def test_a_stored_session_keeps_the_channel_errors(self, client, monkeypatch):
        import research

        async def down(topic, **kw):
            raise UpstreamError("HTTP 503")

        async def nothing(topic, **kw):
            return []

        monkeypatch.setattr(research, "_fetch_github", down)
        monkeypatch.setattr(research, "_fetch_web", nothing)
        body = {"topic": "nas", "channels": ["code", "discourse_web"]}
        live = client.post("/research", json=body).json()
        stored = client.get(f"/research/sessions/{live['session_id']}").json()
        assert stored["errors"] == live["errors"] == {"code": "HTTP 503"}

    def test_empty_topic_returns_400(self, client):
        r = client.post("/research", json={"topic": "   "})
        assert r.status_code == 400

    def test_unknown_session_returns_404(self, client):
        r = client.get("/research/sessions/no-such-session")
        assert r.status_code == 404

    def test_healthz_research_lists_channels(self, client):
        r = client.get("/healthz/research")
        assert r.status_code == 200
        body = r.json()
        assert "channels" in body
        assert "configured_count" in body
        assert "total_channels" in body
        assert body["status"] in ("ok", "degraded")
        assert set(body["channels"].keys()) >= {
            "discourse",
            "code",
            "discourse_web",
        }

    def test_healthz_research_is_degraded_without_web_search(self, client, monkeypatch):
        """No keys at all: Reddit is retired and only keyless GitHub answers."""
        for name in ("OPENROUTER_API_KEY", "GITHUB_PAT", "REDDIT_PUBLIC_FALLBACK"):
            monkeypatch.delenv(name, raising=False)
        body = client.get("/healthz/research").json()
        assert body["status"] == "degraded"
        assert body["channels"]["code"]["usable"] is True
        assert body["channels"]["code"]["configured"] is False
        assert body["channels"]["discourse"]["usable"] is False
        monkeypatch.setenv("OPENROUTER_API_KEY", "k")
        assert client.get("/healthz/research").json()["status"] == "ok"


class TestCurrentProfileGuard:
    """B1 regression: a broken profile.yaml must never resolve to the
    placeholder starter profile and render it over real persona files."""

    def _persona_app(self, tmp_path, *, app):
        db = BrainDB(str(tmp_path / "b.db"))
        db.init_db()
        soul = tmp_path / "soul.md"
        persona_app = FastAPI()
        persona_app.include_router(
            create_persona_router(
                db, app.state.profile_provider, lambda p: {"soul": str(soul)}
            )
        )
        return TestClient(persona_app, raise_server_exceptions=False), soul

    def _break_profile(self, tmp_path, monkeypatch):
        profdir = tmp_path / "profiles" / "broken"
        profdir.mkdir(parents=True)
        (profdir / "profile.yaml").write_text("profile: [unclosed")
        monkeypatch.setenv("CLAWRANGE_PROFILES_DIR", str(tmp_path / "profiles"))
        monkeypatch.setenv("CLAWRANGE_PROFILE", "broken")

    def test_broken_profile_is_5xx_and_writes_nothing(self, tmp_path, monkeypatch, app):
        self._break_profile(tmp_path, monkeypatch)
        monkeypatch.delattr(app.state, "profile", raising=False)
        persona_client, soul = self._persona_app(tmp_path, app=app)
        r = persona_client.post("/persona/render")
        assert r.status_code >= 500
        assert not soul.exists()

    def test_broken_profile_falls_back_to_boot_profile(
        self, tmp_path, monkeypatch, app
    ):
        self._break_profile(tmp_path, monkeypatch)
        boot = Profile(name="cos", raw={"profile": "cos", "assistant": {"name": "Max"}})
        monkeypatch.setattr(app.state, "profile", boot, raising=False)
        persona_client, soul = self._persona_app(tmp_path, app=app)
        r = persona_client.post("/persona/render")
        assert r.status_code == 200
        assert soul.exists()
        assert "Max" in soul.read_text()


class TestTaskInputBounds:
    """POST /task is the queue's public entry: callers may not spoof an
    internal source (persona, schedule, ...) or submit unbounded text."""

    def test_rejects_internal_source(self, client):
        r = client.post("/task", json={"description": "x", "source": "persona"})
        assert r.status_code == 422

    def test_accepts_user_and_system(self, client):
        for src in ("user", "system"):
            r = client.post("/task", json={"description": "x", "source": src})
            assert r.status_code == 200, src

    def test_rejects_oversized_description(self, client):
        r = client.post("/task", json={"description": "x" * 4001})
        assert r.status_code == 422

    def test_rejects_empty_description(self, client):
        r = client.post("/task", json={"description": "   "})
        assert r.status_code == 422


class TestEmbeddingWiring:
    def test_startup_uses_configured_model_table(self, brain_db):
        import embeddings

        if not brain_db._has_vec:
            pytest.skip("sqlite-vec unavailable")
        assert brain_db._vec_table == embeddings.config().table

    def test_healthz_reports_embedding_model(self, client):
        import embeddings

        data = client.get("/healthz").json()["brain"]
        assert data["embedding_model"] == embeddings.config().model
        assert data["vectors"] == 0
