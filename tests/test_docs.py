"""The docs and personas must agree with what the stack does."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RUNBOOKS = ["docs/homelab-guide.md", "docs/claude-connector.md"]


def _paragraphs(rel: str) -> list[str]:
    return re.split(r"\n\s*\n", (ROOT / rel).read_text())


@pytest.mark.parametrize("rel", RUNBOOKS)
def test_a_runbook_step_names_the_production_start_too(rel):
    """`make start` on a production stack drops its overlay: the Tailscale
    port goes and the dev mount comes back."""
    steps = [p for p in _paragraphs(rel) if re.search(r"`make start`", p)]
    assert steps
    for step in steps:
        assert "make start-prod" in step, step


COMMAND_TEXTS = [
    ROOT / "README.md",
    ROOT / "openclaw" / "HEARTBEAT.md",
    ROOT / "docs" / "multi-tenant-guide.md",
    *sorted((ROOT / "config" / "profiles").glob("*/*.yaml")),
    *sorted((ROOT / "workflows" / "persona_templates").glob("*.md")),
]


@pytest.mark.parametrize("path", COMMAND_TEXTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_command_reference_uses_the_bang_form(path):
    """From Telegram OpenClaw takes a message starting with ! as a shell
    command, so ClawRange never sees it."""
    hits = re.findall(r"(?m)^\s*![a-z]+.*|[`\"]![a-z]+", path.read_text())
    assert not hits


def test_the_decision_index_agrees_with_its_entries():
    text = (ROOT / "docs" / "tradeoffs.md").read_text()
    index = dict(re.findall(r"^\| (TR-\d+) \| [^|]+ \| (\w+) \|", text, re.M))
    entries = dict(
        re.findall(r"^## (TR-\d+): [\s\S]*?^- \*\*Status\*\*: (\w+)", text, re.M)
    )
    assert index == entries


def test_readme_links_every_guide():
    readme = (ROOT / "README.md").read_text()
    guides = [p.name for p in (ROOT / "docs").glob("*.md")]
    assert guides
    assert not [name for name in guides if f"(docs/{name})" not in readme]
