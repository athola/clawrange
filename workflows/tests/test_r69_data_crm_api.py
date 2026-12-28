"""CRM routes, natural-language queries and the REST adapter: fixes from the
PR #69 review."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from crm import query
from crm.rest_adapter import RestCRM
from crm.sqlite_adapter import SQLiteCRM
from crm_api import create_crm_router
from errors import UpstreamError

SPEC = {
    "id": "portal",
    "source": {"kind": "http_csv", "url": "https://p.test/x"},
    "transform": {"kind": "leads_clean", "required": ["email"]},
    "sink": {"kind": "crm"},
}


@pytest.fixture
def crm(tmp_path):
    adapter = SQLiteCRM(str(tmp_path / "crm.db"))
    adapter.init()
    return adapter


# ─── natural-language queries ───────────────────────────────────────

WINDOW = {
    "name": "t",
    "params": {"w": {"type": "duration", "default": "7d"}},
    "sql": "SELECT 1 AS n",
}


def _api(crm, *, llm=None, http_client=None, templates=()):
    profile = SimpleNamespace(
        crm={"adapter": "x"},
        connectors=[SPEC],
        connector=lambda cid: SPEC if cid == "portal" else None,
        query_templates=lambda: list(templates),
    )
    app = FastAPI()
    app.include_router(
        create_crm_router(profile, crm, llm=llm, http_client=http_client)
    )
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("params", ['["7d"]', '"7d"', "7"])
def test_params_that_are_not_an_object_are_no_match(crm, params):
    async def llm(prompt):
        return f'{{"template": "t", "params": {params}}}'

    resp = _api(crm, llm=llm, templates=[WINDOW]).post(
        "/crm/query", json={"prompt": "q"}
    )
    assert resp.status_code == 200
    assert resp.json()["template"] is None


def test_question_on_a_rest_crm_is_not_implemented():
    async def llm(prompt):
        return '{"template": "t", "params": {}}'

    resp = _api(RestCRM({}), llm=llm, templates=[WINDOW]).post(
        "/crm/query", json={"prompt": "q"}
    )
    assert resp.status_code == 501


def test_two_text_params_keep_their_own_values(crm):
    crm.upsert(
        "leads",
        [
            {"email": "a@x.test", "name": "Ann", "source": "portal"},
            {"email": "b@x.test", "name": "Ann", "source": "referral"},
        ],
        "email",
    )
    template = {
        "params": {"who": {"type": "string"}, "src": {"type": "string"}},
        "sql": "SELECT email FROM leads WHERE name LIKE :who_like ESCAPE '\\'"
        " AND source = :src",
    }
    rows = query.run_query(crm, template, {"who": "An", "src": "referral"})
    assert rows == [{"email": "b@x.test"}]
    # :q and :like would be ambiguous, so using them is an error, not a guess.
    template["sql"] = "SELECT email FROM leads WHERE name LIKE :like ESCAPE '\\'"
    with pytest.raises(ValueError, match="like"):
        query.run_query(crm, template, {"who": "An", "src": "referral"})


# ─── REST adapter ───────────────────────────────────────────────────


def _rest(payload, seen=None, **objects):
    def handler(request):
        if seen is not None:
            seen.append((request.method, request.url.path))
        if request.method != "GET":
            return httpx.Response(201, json={})
        if isinstance(payload, str):
            return httpx.Response(200, text=payload)
        return httpx.Response(200, json=payload)

    leads = {"create": "POST /leads", "list": "GET /leads", **objects}
    client = httpx.Client(
        base_url="https://crm.test", transport=httpx.MockTransport(handler)
    )
    return RestCRM(
        {"base_url": "https://crm.test", "objects": {"leads": leads}}, client
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"data": [{"email": "a@x.test"}]},
        {"results": None},
        {},
        "plain text",
        7,
        ["a@x.test"],
        [{"id": 1, "properties": {"email": "a@x.test"}}],
    ],
)
def test_unknown_list_shape_is_an_error_not_a_new_lead(payload):
    seen: list = []
    with pytest.raises(UpstreamError):
        _rest(payload, seen).upsert("leads", [{"email": "a@x.test"}], "email")
    assert all(method == "GET" for method, _ in seen)


@pytest.mark.parametrize("payload", [[], {"results": []}])
def test_known_empty_list_still_creates(payload):
    assert _rest(payload).upsert("leads", [{"email": "a@x.test"}], "email") == 1


def test_leads_route_reports_an_unknown_shape_as_502():
    resp = _api(_rest({"data": []})).get("/crm/leads")
    assert resp.status_code == 502


@pytest.mark.parametrize("record", [{"email": "a@x.test"}, {"id": ""}, {"id": None}])
def test_record_without_an_id_is_never_patched(record):
    seen: list = []
    crm = _rest([{"email": "a@x.test", **record}], seen, update="PATCH /leads/{id}")
    with pytest.raises(UpstreamError, match="id"):
        crm.upsert("leads", [{"email": "a@x.test"}], "email")
    assert seen == [("GET", "/leads")]


def test_record_with_id_zero_is_patched():
    seen: list = []
    crm = _rest([{"id": 0, "email": "a@x.test"}], seen, update="PATCH /leads/{id}")
    assert crm.upsert("leads", [{"email": "a@x.test"}], "email") == 1
    assert seen[-1] == ("PATCH", "/leads/0")


def test_sync_route_says_why_nothing_was_kept(crm):
    portal = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, text="E-mail,Name\na@x.test,A\n")
        )
    )
    client = _api(crm, http_client=portal)
    resp = client.post("/crm/sync/portal")
    assert resp.status_code == 502
    assert "kept none of 1" in resp.json()["detail"]
