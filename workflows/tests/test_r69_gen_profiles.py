"""Profiles and learnings: settings that would break later fail or fall back."""

import pytest

import persona_learning as pl
from persona import render_ops_persona, render_persona
from tenant_profile import ProfileError, _validate_query_template, load_profile


def _load(tmp_path, body: str):
    (tmp_path / "x").mkdir(exist_ok=True)
    (tmp_path / "x/profile.yaml").write_text(f"profile: x\n{body}")
    return load_profile("x", profiles_dir=tmp_path)


@pytest.mark.parametrize("value", ["", '""', '"  "'])
def test_blank_role_and_channel_render_the_defaults(tmp_path, value):
    body = f"assistant:\n  name: A\n  role: {value}\n  channel: {value}\n"
    text = render_persona(_load(tmp_path, body))
    assert "operations assistant" in text
    assert "telegram" in text


@pytest.mark.parametrize("key", ["role", "channel"])
def test_non_text_role_or_channel_is_rejected(tmp_path, key):
    with pytest.raises(ProfileError, match=f"assistant.{key} must be text"):
        _load(tmp_path, f"assistant:\n  name: A\n  {key}: 5\n")


def test_ops_persona_renders_without_an_owner(tmp_path):
    p = _load(tmp_path, "assistant:\n  name: A\n  ops: {agent: a-ops}\n")
    text = render_ops_persona(p)
    assert text is not None and "{{" not in text


@pytest.mark.parametrize(
    ("section", "line"),
    [
        ("home_assistant", "url: 5"),
        ("home_assistant", "token: true"),
        ("home_assistant", "token: 12345"),
        ("kuma", "url: 0"),
        ("kuma", "slug: 7"),
        ("census", "url: false"),
    ],
)
def test_homelab_text_settings_must_be_text(tmp_path, section, line):
    """They used to load, then silently turn the source off."""
    key = line.split(":")[0]
    with pytest.raises(ProfileError, match=f"homelab.{section}.{key} must be text"):
        _load(tmp_path, f"homelab:\n  {section}:\n    {line}\n")


def test_homelab_numbers_and_unset_settings_still_load(tmp_path):
    body = (
        "homelab:\n  home_assistant: {url: '${R69_UNSET}', token: '', battery_low: 20}"
        "\n  census: {url: '', max_age_hours: 13}\n"
    )
    assert _load(tmp_path, body).homelab


@pytest.mark.parametrize("bind", ["like", "name_like"])
def test_every_like_bind_needs_escape(bind):
    """A parameter's own `:<name>_like` holds escaped wildcards too."""
    sql = f"SELECT * FROM leads WHERE name LIKE :{bind}"
    template = {"name": "t", "sql": sql, "params": {"name": {"type": "string"}}}
    with pytest.raises(ProfileError, match="ESCAPE"):
        _validate_query_template(template)
    _validate_query_template({**template, "sql": sql + " ESCAPE '\\'"})


class TestOverlay:
    @staticmethod
    def _write(monkeypatch, tmp_path, body: str) -> None:
        monkeypatch.setenv("CLAWRANGE_PROFILES_DIR", str(tmp_path))
        (tmp_path / "x").mkdir()
        (tmp_path / "x/learned.yaml").write_text(body)

    @pytest.mark.parametrize(
        "body", ["learned: [a: b: c\n", "- just a list\n", "learned: text\n"]
    )
    def test_malformed_file_raises_naming_it(self, monkeypatch, tmp_path, body):
        """Never []: persona-export would then write over the file."""
        self._write(monkeypatch, tmp_path, body)
        with pytest.raises(ValueError, match="learned.yaml"):
            pl.load_overlay("x")

    @pytest.mark.parametrize("body", ["", "learned:\n", "learned: []\n"])
    def test_empty_file_is_empty(self, monkeypatch, tmp_path, body):
        self._write(monkeypatch, tmp_path, body)
        assert pl.load_overlay("x") == []

    def test_one_plain_text_entry_does_not_lose_the_rest(self, brain_db):
        overlay = ["plain text", {"content": 5}, {"content": "Lead with the answer."}]
        assert pl.seed_overlay(brain_db, "x", overlay) == 1
        [row] = brain_db.list_learnings(profile="x")
        assert row["content"] == "Lead with the answer."
