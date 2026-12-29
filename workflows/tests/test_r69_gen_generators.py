"""Schedule rows say what really happened: outages, skips and lost gates."""

from unittest.mock import AsyncMock

import pytest

import github_search
import persona_api
import tenant_profile
from errors import UpstreamError
from generators import GENERATORS, homelab_jobs, money, reflection, scans
from homelab.config import HomelabConfig
from scheduler import status_kind
from tests.helpers import pending_descs


def _row(brain_db, kind: str) -> str:
    brain_db.upsert_schedule("s", "S", kind, "0 8 * * *")
    brain_db.update_schedule_status("s", "2026-01-01T00:00:00+00:00", "old")
    return "s"


def _status(brain_db) -> str:
    return brain_db.get_schedule("s")["last_status"]


class TestPersonaReflect:
    @staticmethod
    def _llm(monkeypatch, reply):
        call = AsyncMock(return_value=reply)
        monkeypatch.setattr("llm_proxy._llm_call", call)
        return call

    @pytest.mark.parametrize(
        ("reply", "status", "kind"),
        [
            (None, "error: no LLM tier answered", "error"),
            ("None.", "ok (nothing suggested)", "ok"),
            ("Lead with the answer.", "ok (1 proposal queued)", "ok"),
            ("x" * 501, "ok (suggestion rejected: content exceeds 500 chars)", "ok"),
        ],
    )
    @pytest.mark.asyncio
    async def test_status(self, monkeypatch, brain_db, reply, status, kind):
        self._llm(monkeypatch, reply)
        sid = _row(brain_db, "persona_reflect")
        await reflection.persona_reflect_generator(
            brain_db, profile_name="cos", schedule_id=sid
        )
        assert _status(brain_db) == status
        assert status_kind(status) == kind

    @pytest.mark.asyncio
    async def test_prompt_claims_no_conversations(self, monkeypatch, brain_db):
        """Nothing about the operator is attached, so the prompt says so."""
        call = self._llm(monkeypatch, "none")
        await reflection.persona_reflect_generator(brain_db, profile_name="cos")
        prompt = call.await_args.args[0]
        assert "recent operator interactions" not in prompt
        assert "have not been given any conversation" in prompt

    def test_on_demand_reflection_reports_the_outage(self, monkeypatch, brain_db):
        self._llm(monkeypatch, None)
        with pytest.raises(UpstreamError, match="no LLM tier answered"):
            persona_api.reflect_now(brain_db, "cos")

    def test_route_answers_502_during_an_outage(self, monkeypatch, client):
        self._llm(monkeypatch, None)
        resp = client.post("/persona/reflect")
        assert resp.status_code == 502
        assert "no LLM tier answered" in resp.json()["detail"]


class TestIncomeReview:
    @pytest.mark.asyncio
    async def test_unreadable_profile_queues_nothing(self, monkeypatch, brain_db):
        """Without the profile, nobody knows whether the ledger gate applies."""

        def broken(*a, **k):
            raise tenant_profile.ProfileError("bad yaml")

        notify = AsyncMock(return_value=True)
        monkeypatch.setattr("telegram.notify", notify)
        monkeypatch.setattr("tenant_profile.load_profile", broken)
        sid = _row(brain_db, "income_review")
        await money.income_review_generator(brain_db, schedule_id=sid)
        assert pending_descs(brain_db=brain_db) == []
        assert _status(brain_db).startswith("error: profile unavailable")
        notify.assert_not_awaited()


@pytest.mark.parametrize("kind", ["homelab_watch", "homelab_report"])
@pytest.mark.asyncio
async def test_unconfigured_homelab_replaces_the_old_status(
    monkeypatch, brain_db, kind
):
    monkeypatch.setattr(homelab_jobs, "_homelab_config", lambda name: HomelabConfig())
    sid = _row(brain_db, kind)
    await GENERATORS[kind](brain_db, schedule_id=sid)
    assert _status(brain_db) == "skipped: no source configured"


class TestAwesomeListsStatus:
    @pytest.mark.parametrize(
        ("lists", "status"),
        [
            (["a/bad"], "error: no list could be read (a/bad)"),
            (["a/good"], "ok (1/1 lists read, 1 tasks queued)"),
            (
                ["a/good", "a/bad"],
                "ok (1/2 lists read, 1 tasks queued); unreadable: a/bad",
            ),
            ([], "skipped: no lists configured"),
        ],
    )
    @pytest.mark.asyncio
    async def test_status(self, monkeypatch, brain_db, lists, status):
        async def check(owner, repo, urls):
            return None if repo == "bad" else dict.fromkeys(urls, False)

        monkeypatch.setattr(github_search, "check_awesome_list", check)
        monkeypatch.setattr("tenant_profile.active_profile", lambda: None)
        brain_db.upsert_project("p", "o", "r")
        sid = _row(brain_db, "awesome_lists_watch")
        await scans.awesome_lists_watch_generator(
            brain_db, lists=lists, schedule_id=sid
        )
        assert _status(brain_db) == status
