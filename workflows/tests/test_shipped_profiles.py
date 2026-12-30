"""Every profile shipped in config/profiles must load and validate.

A YAML syntax error in one profile (an invalid escape) once passed the whole
suite because no test loaded that file.
"""

import pathlib
import re
import textwrap

import pytest
import yaml

from chat_commands import _COMMAND_REFERENCE
from commands import REGISTRY
from crm.query import find_template, run_query
from crm.sqlite_adapter import SQLiteCRM
from generators import GENERATORS, seeding
from heartbeat import QUIET_REPLY
from research_router import _RESEARCH_INTENT, _RESEARCH_TARGET, TOME_TASK_RE
from tenant_profile import load_profile

PROFILES = pathlib.Path(__file__).resolve().parents[2] / "config" / "profiles"
NAMES = sorted(p.parent.name for p in PROFILES.glob("*/profile.yaml"))


def test_profiles_found():
    assert {"starter", "marketing", "lead-crm"} <= set(NAMES)


@pytest.mark.parametrize("name", NAMES)
def test_shipped_profile_loads(name):
    p = load_profile(name, profiles_dir=PROFILES, known_generator_kinds=set(GENERATORS))
    assert p.name == name


def test_marketing_ships_its_identity_and_no_dead_command():
    """No identity block means IDENTITY.md is never rendered, and `!remember`
    is not a command: the persona would promise something nothing handles."""
    p = load_profile(
        "marketing", profiles_dir=PROFILES, known_generator_kinds=set(GENERATORS)
    )
    identity = p.assistant.get("identity") or {}
    assert identity.get("name") == p.assistant["name"]
    assert identity.get("creature") and identity.get("vibe") and identity.get("emoji")
    assert "!remember" not in (PROFILES / "marketing/profile.yaml").read_text()


def test_marketing_persona_names_only_what_works():
    """The assistant's web_fetch takes a URL alone: no method and no token, so
    the HTTP API is out of its reach. A command it hands the operator must be
    one the proxy answers."""
    p = load_profile(
        "marketing", profiles_dir=PROFILES, known_generator_kinds=set(GENERATORS)
    )
    text = p.assistant["persona_markdown"]
    assert not re.search(r"\b(GET|POST|DELETE) +(/|http)|msp-workflows|5678", text)
    help_text = _COMMAND_REFERENCE + REGISTRY.help_text()
    commands = re.findall(r"`(/\w+(?: [a-z]+)?)", text)
    assert {"/tasks", "/scan web", "/ledger month"} <= set(commands)
    for command in commands:
        name = command if command in help_text else command.split()[0]
        assert re.search(rf"{re.escape(name)}\b", help_text), command
    assert set(p.assistant["search_hygiene"]["strip_headings"]) <= set(
        text.splitlines()
    )
    assert QUIET_REPLY in text and "heartbeat_ok" not in text


def test_the_persona_research_task_reaches_the_research_channels():
    line = "Research vector databases on Reddit, GitHub and the web"
    assert _RESEARCH_INTENT.search(line) and _RESEARCH_TARGET.search(line)
    assert TOME_TASK_RE.search("research:tome: vector databases")


def test_an_operators_own_income_review_is_kept_and_not_doubled(brain_db):
    p = load_profile(
        "marketing", profiles_dir=PROFILES, known_generator_kinds=set(GENERATORS)
    )
    brain_db.upsert_schedule(
        "weekly-income-review", "My review", "income_review", "0 9 * * mon", {}
    )
    seeding.seed_from_profile(brain_db, p)
    (row,) = [s for s in brain_db.list_schedules() if s["kind"] == "income_review"]
    assert (row["name"], row["cron"]) == ("My review", "0 9 * * mon")


REPO = PROFILES.parents[1]


@pytest.mark.parametrize("kind", ["api_key", "basic", "login_form"])
@pytest.mark.parametrize(
    "path", ["config/profiles/lead-crm/profile.yaml", "docs/multi-tenant-guide.md"]
)
def test_commented_auth_examples_are_valid_yaml(path, kind):
    """The file invites the operator to uncomment them."""
    lines = (REPO / path).read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if re.match(rf" *# {kind}:", ln))
    block = [lines[start]]
    for line in lines[start + 1 :]:
        if not re.match(r" *#   ", line):
            break
        block.append(line)
    text = textwrap.dedent("\n".join(re.sub(r"^( *)# ", r"\1", ln) for ln in block))
    (values,) = yaml.safe_load(text).values()
    assert {"api_key": "value", "basic": "password", "login_form": "export_path"}[
        kind
    ] in values
    assert all(isinstance(v, str) for v in values.values())


def test_lead_lookup_treats_wildcards_literally(tmp_path):
    p = load_profile(
        "lead-crm", profiles_dir=PROFILES, known_generator_kinds=set(GENERATORS)
    )
    t = find_template(p.query_templates(), "lead_lookup")
    crm = SQLiteCRM(str(tmp_path / "c.db"))
    crm.init()
    crm.upsert(
        "leads",
        [
            {"name": "50% off sale", "email": "a@x.com"},
            {"name": "Fifty", "email": "b@x.com"},
        ],
        "email",
    )
    names = [r["name"] for r in run_query(crm, t, {"q": "50%"})]
    assert names == ["50% off sale"]
