"""Tests for persona rendering (FR-2)."""

from __future__ import annotations

import pathlib

from persona import (
    compose_persona,
    render_all,
    render_identity,
    render_persona,
)
from tenant_profile import Profile, load_profile


def _real_profiles_dir():
    return pathlib.Path(__file__).resolve().parent.parent.parent / "config" / "profiles"


def test_render_uses_verbatim_persona_markdown():
    p = Profile(
        "x",
        {
            "profile": "x",
            "assistant": {
                "name": "John-117",
                "persona_markdown": "# John-117\n\nThe operator's assistant.",
            },
        },
    )
    out = render_persona(p)
    assert "John-117" in out
    assert "The operator's assistant." in out


def test_render_structured_includes_fields():
    p = Profile(
        "acme",
        {
            "profile": "acme",
            "assistant": {
                "name": "Acme Bot",
                "role": "sales operations assistant",
                "owner": {
                    "name": "Dana",
                    "org": "Acme Co",
                    "context": "Acme sells HVAC.",
                },
                "capabilities": ["Sync leads hourly", "Answer lead questions"],
                "channel": "telegram",
            },
        },
    )
    out = render_persona(p)
    assert "Acme Bot" in out
    assert "sales operations assistant" in out
    assert "Acme Co" in out
    assert "Acme sells HVAC." in out
    assert "Sync leads hourly" in out
    assert "Answer lead questions" in out


def test_render_structured_is_generic():
    p = Profile(
        "acme",
        {
            "profile": "acme",
            "assistant": {
                "name": "Acme Bot",
                "role": "assistant",
                "owner": {"context": "generic context"},
                "capabilities": ["do a thing"],
            },
        },
    )
    out = render_persona(p).lower()
    for banned in ("john-117", "alex", "eridanus", "webai"):
        assert banned not in out


def test_template_and_source_are_generic():
    root = pathlib.Path(__file__).resolve().parents[1]
    tmpl = root / "persona_templates" / "soul.template.md"
    src = root / "persona.py"
    for f in (tmpl, src):
        low = f.read_text().lower()
        for banned in ("john-117", "eridanus", "webai", "alex"):
            assert banned not in low, f"{f} leaks '{banned}'"


def test_marketing_render_contains_john117():
    p = load_profile("marketing", profiles_dir=_real_profiles_dir())
    out = render_persona(p)
    assert "John-117" in out


def test_render_identity_fills_fields_and_defaults_name():
    p = Profile(
        name="t",
        raw={
            "profile": "t",
            "assistant": {
                "name": "Max",
                "identity": {
                    "creature": "Chief of Staff",
                    "vibe": "sharp",
                    "emoji": "🎯",
                },
            },
        },
    )
    out = render_identity(p)
    assert "**Name:** Max" in out  # defaults to assistant.name
    assert "**Creature:** Chief of Staff" in out
    assert "🎯" in out


def test_compose_appends_learned_region_and_is_non_destructive():
    p = Profile(name="t", raw={"profile": "t", "assistant": {"name": "Max"}})
    learnings = [
        {
            "kind": "persona",
            "target": "Communication",
            "content": "Lead with the recommendation.",
        }
    ]
    out = compose_persona(p, learnings)
    assert "## Learned" in out
    assert "Communication" in out and "Lead with the recommendation." in out
    # base persona still present
    assert "Max" in out
    # no learnings -> no Learned region
    assert "## Learned" not in compose_persona(p, [])


def test_render_all_writes_targets(tmp_path):
    # Identity is rendered only for a profile that declares an identity block.
    p = Profile(
        name="t",
        raw={"profile": "t", "assistant": {"name": "Max", "identity": {"vibe": "v"}}},
    )
    soul = tmp_path / "soul.md"
    ident = tmp_path / "IDENTITY.md"
    res = render_all(p, {"soul": str(soul), "identity": str(ident)}, [])
    assert res == {"soul": True, "identity": True}
    assert "Max" in soul.read_text() and "Name:** Max" in ident.read_text()


def test_render_all_unwritable_target_returns_false(tmp_path):
    """render_all's no-raise contract: an unwritable target reports False
    instead of raising, so approve never 500s after committing DB status."""

    p = Profile("x", {"profile": "x", "assistant": {"name": "Max"}})
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    target = blocker / "soul.md"  # parent is a file -> OSError on write
    result = render_all(p, {"soul": str(target)}, [])
    assert result == {"soul": False}


def test_learned_region_flattens_stored_multiline_content():
    """Defense in depth: rows that predate input validation (or arrive via a
    hand-edited learned.yaml) still render as a single bullet."""
    p = Profile(name="t", raw={"profile": "t", "assistant": {"name": "Max"}})
    evil = [{"kind": "persona", "target": "A\nB", "content": "x\n## Injected\ny"}]
    out = compose_persona(p, evil)
    # Mid-line "##" is inert text; only a line *starting* with it is a heading.
    assert not any(line.startswith("## Injected") for line in out.splitlines())
    assert "- **A B:** x ## Injected y" in out


def test_render_all_logs_unwritable_target(tmp_path, caplog):
    p = Profile("x", {"profile": "x", "assistant": {"name": "Max"}})
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    with caplog.at_level("WARNING", logger="clawrange.persona"):
        render_all(p, {"soul": str(blocker / "soul.md")}, [])
    assert "soul.md" in caplog.text


def test_render_all_leaves_no_temp_files(tmp_path):
    p = Profile("x", {"profile": "x", "assistant": {"name": "Max"}})
    render_all(p, {"soul": str(tmp_path / "soul.md")}, [])
    assert sorted(f.name for f in tmp_path.iterdir()) == ["soul.md"]


def test_every_persona_renders_with_only_the_workflows_folder(tmp_path):
    """GIVEN the container's view (workflows/ as /app, no openclaw/ beside it)
    WHEN persona, identity and ops files render THEN none is missing its
    template: /persona/render and learning approvals failed with a 500."""
    import shutil
    import subprocess
    import sys

    workflows = pathlib.Path(__file__).resolve().parents[1]
    app = tmp_path / "app"
    ignore = shutil.ignore_patterns("tests", "__pycache__", ".*")
    shutil.copytree(workflows, app, ignore=ignore)
    code = (
        "from persona import render_all\n"
        "from tenant_profile import Profile\n"
        "ops = {'agent': 'x-ops', 'name': 'Ops'}\n"
        "a = {'name': 'X', 'identity': {'name': 'X'}, 'ops': ops}\n"
        "t = {'soul': 'o/soul.md', 'identity': 'o/identity.md',"
        " 'ops_soul': 'o/ops.md'}\n"
        "p = Profile(name='t', raw={'profile': 't', 'assistant': a})\n"
        "out = render_all(p, t, [])\n"
        "assert len(out) == 3 and all(out.values()), out\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=app,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-800:]
