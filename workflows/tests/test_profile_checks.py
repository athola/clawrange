"""What profile validation refuses at load, and what it only warns about."""

from __future__ import annotations

import copy

import pytest
import yaml

from tenant_profile import Profile, ProfileError, default_profiles_dir, validate

KINDS = {"pipeline", "crm_digest"}


@pytest.fixture
def raw() -> dict:
    """The shipped lead-crm profile, to break in one place per test."""
    path = default_profiles_dir() / "lead-crm" / "profile.yaml"
    return yaml.safe_load(path.read_text())


def _validate(raw: dict) -> None:
    validate(Profile("lead-crm", raw), known_generator_kinds=KINDS)


def _template(raw: dict, name: str) -> dict:
    return next(t for t in raw["crm"]["query_templates"] if t["name"] == name)


def _digest(raw: dict, *queries: str) -> None:
    raw["seeds"]["schedules"][1]["kwargs"]["queries"] = list(queries)


# ─── refused: could never work ──────────────────────────────────────


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda r: _digest(r, "new_lead_count"), "new_lead_count"),
        (lambda r: _digest(r, "lead_lookup"), "'q' is required"),
        (lambda r: _digest(r, "gone", "lead_lookup"), "gone.*'q' is required"),
        (lambda r: r.pop("crm"), "needs a crm block"),
    ],
)
def test_schedule_that_cannot_run_is_refused(raw, change, match):
    change(raw)
    with pytest.raises(ProfileError, match=match):
        _validate(raw)


@pytest.mark.parametrize(
    ("sql", "match"),
    [
        (None, "empty"),
        ("DELETE FROM leads", "read-only"),
        ("WITH a AS (SELECT 1) DELETE FROM leads", "not authorized"),
        ("SELECT COUNT(* FROM leads", "syntax"),
        ("SELECT COUNT(*) FROM leads WHERE created_at >= :sinse", "sinse"),
    ],
)
def test_template_sql_that_cannot_run_is_refused(raw, sql, match):
    _template(raw, "new_leads_count")["sql"] = sql
    with pytest.raises(ProfileError, match=f"new_leads_count.*{match}"):
        _validate(raw)


def test_bad_parameter_defaults_are_refused(raw):
    broken = copy.deepcopy(raw)
    _template(broken, "new_leads_count")["params"]["window"]["default"] = "7 dayz"
    with pytest.raises(ProfileError, match="invalid duration"):
        _validate(broken)
    _template(raw, "leads_over_time")["params"]["bucket"]["default"] = "month"
    with pytest.raises(ProfileError, match="must be one of"):
        _validate(raw)


@pytest.mark.parametrize(
    ("leads", "match"),
    [
        ({"create": "POST /leads"}, "'list'"),
        ({"list": "GET /leads"}, "'create'"),
        ({"create": "POST/leads", "list": "GET /leads"}, "METHOD /path"),
        ({"create": "POST /leads", "list": ["GET /leads"]}, "METHOD /path"),
    ],
)
def test_rest_crm_that_cannot_sync_is_refused(raw, leads, match):
    raw["crm"]["rest"]["objects"] = {"leads": leads}
    _validate(raw)  # not in use while the adapter is sqlite
    raw["crm"]["adapter"] = "rest"
    with pytest.raises(ProfileError, match=match):
        _validate(raw)


def test_unknown_ledger_key_is_refused(raw):
    raw["ledger"] = {"books": ["business"], "max_amout": 500}
    with pytest.raises(ProfileError, match="max_amout"):
        _validate(raw)


@pytest.mark.parametrize("block", ["identity", "ops"])
def test_unknown_keys_of_mixed_types_are_named(raw, block):
    raw["assistant"][block] = {1: "x", "nmae": "y"}
    with pytest.raises(ProfileError, match=f"assistant.{block}.*'1', 'nmae'"):
        _validate(raw)


def test_unknown_outreach_channels_of_mixed_types_are_named(raw):
    raw["outreach"] = {"venue_actions": {1: "x", "redit": "y"}}
    with pytest.raises(ProfileError, match="'1', 'redit'"):
        _validate(raw)


@pytest.mark.parametrize("kind", ["api_key", "basic"])
@pytest.mark.parametrize("value", ["KEY", ""])  # "" is an unset ${VAR}
def test_auth_given_as_text_is_refused(raw, kind, value):
    broken = {"kind": kind, kind: value}
    source = copy.deepcopy(raw)
    source["connectors"][0]["source"]["auth"] = broken
    with pytest.raises(ProfileError, match=f"portal-leads.*{kind} must be a mapping"):
        _validate(source)
    raw["crm"]["rest"]["auth"] = broken
    raw["crm"]["adapter"] = "rest"
    with pytest.raises(ProfileError, match=f"crm.rest.auth.{kind} must be a mapping"):
        _validate(raw)


@pytest.mark.parametrize("path", ["/l/{lead_id}", "/l/{}", "/l/{id", "/l/{id.x}"])
def test_update_path_with_another_placeholder_is_refused(raw, path):
    leads = {"create": "POST /l", "list": "GET /l", "update": "PATCH /l/{id}"}
    raw["crm"].update(adapter="rest", rest={"objects": {"leads": leads}})
    _validate(raw)
    leads["update"] = f"PATCH {path}"
    with pytest.raises(ProfileError, match="leads.update.*{id}"):
        _validate(raw)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("owner", "Dana"),
        ("capabilities", "Sync leads"),
        ("capabilities", [{"Sync": "leads"}]),
        ("persona_markdown", ["You are"]),
    ],
)
def test_assistant_fields_of_the_wrong_type_are_refused(raw, key, value):
    raw["assistant"][key] = value
    with pytest.raises(ProfileError, match=f"assistant.{key}"):
        _validate(raw)
    raw["assistant"][key] = None
    _validate(raw)


# ─── accepted ───────────────────────────────────────────────────────


def test_switching_the_adapter_to_rest_still_loads(raw):
    raw["crm"]["adapter"] = "rest"
    _validate(raw)


@pytest.mark.parametrize(
    ("change", "word"),
    [
        (lambda r: _lead_mapping(r).update({"Mobile": "phone_number"}), "phone_number"),
        (lambda r: r["crm"].update(adapter="rest"), "crm-digest"),
        (lambda r: _repeat(r["connectors"]), "portal-leads"),
        (lambda r: _repeat(r["seeds"]["schedules"]), "lead-sync"),
        (lambda r: _repeat(r["crm"]["query_templates"]), "new_leads_count"),
        # The database may hold tables and columns of the operator's own.
        (
            lambda r: _template(r, "new_leads_count").update(sql="SELECT 1 FROM deals"),
            "deals",
        ),
        (
            lambda r: _template(r, "new_leads_count").update(
                sql="SELECT region FROM leads"
            ),
            "region",
        ),
    ],
)
def test_ignored_or_unprovable_settings_only_warn(raw, change, word, caplog):
    change(raw)
    _validate(raw)
    assert word in caplog.text


@pytest.mark.parametrize("dead", ["gone", "lead_lookup"])
def test_a_digest_with_one_dead_query_still_loads(raw, dead, caplog):
    """The digest sends the rest and names that one, so it does work."""
    _digest(raw, "new_leads_count", dead)
    _validate(raw)
    assert dead in caplog.text


def test_a_blank_text_default_means_the_caller_must_give_it(raw):
    _template(raw, "lead_lookup")["params"]["q"]["default"] = ""
    _validate(raw)


def test_shipped_profile_has_no_warnings(raw, caplog):
    _validate(raw)
    assert not caplog.records


def _lead_mapping(raw: dict) -> dict:
    return raw["connectors"][0]["transform"]["mapping"]


def _repeat(items: list) -> None:
    items.append(copy.deepcopy(items[0]))
