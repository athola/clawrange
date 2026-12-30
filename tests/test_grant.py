"""scripts/grant.sh: the owner's laptop-side grant of single files to OpenClaw.

OpenClaw has no view of the owner's home (TR-024). A granted file is copied
into data/openclaw-grants, which is mounted read-only as granted/ in both
agents' workspaces. These tests run the script against a temp HOME.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "grant.sh"


@pytest.fixture()
def env(tmp_path):
    home = tmp_path / "home"
    grants = tmp_path / "grants"
    (home / "notes").mkdir(parents=True)
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_ed25519").write_text("PRIVATE KEY")
    (home / "notes" / "garden.md").write_text("mulch beds\n")
    return {"home": home, "grants": grants}


def run(env, *args, **extra):
    e = {
        "PATH": os.environ["PATH"],
        "HOME": str(env["home"]),
        "GRANTS_DIR": str(env["grants"]),
        **extra,
    }
    return subprocess.run(
        ["bash", str(SCRIPT), *args], env=e, capture_output=True, text=True
    )


def granted(env) -> list[str]:
    d = env["grants"]
    return sorted(p.name for p in d.iterdir() if p.is_file()) if d.exists() else []


def test_grant_copies_one_file_and_indexes_it(env):
    proc = run(env, "grant", str(env["home"] / "notes" / "garden.md"))
    assert proc.returncode == 0, proc.stderr
    assert (env["grants"] / "garden.md").read_text() == "mulch beds\n"
    index = (env["grants"] / "INDEX.md").read_text()
    assert "garden.md" in index and "notes/garden.md" in index
    assert run(env, "list").stdout.count("garden.md") >= 1


def test_regrant_of_the_same_source_refreshes_the_copy(env):
    src = env["home"] / "notes" / "garden.md"
    run(env, "grant", str(src))
    src.write_text("edging too\n")
    assert run(env, "grant", str(src)).returncode == 0
    assert (env["grants"] / "garden.md").read_text() == "edging too\n"


@pytest.mark.parametrize(
    "rel",
    [
        ".ssh/id_ed25519",
        ".env",
        "clawrange/.env",
        ".claude/projects/x.jsonl",
        "notes/api-token.txt",
        "notes/server.pem",
        ".config/gh/hosts.yml",
        "prod.env",
        "SERVER.PEM",
        "notes/cert.jks",
        "notes/app.keystore",
        "notes/seed.ovpn",
        "notes/host.ppk",
        "notes/AuthKey.p8",
        "notes/mail.gpg",
        "notes/mail.asc",
        "notes/ID_RSA.bak",
        ".npmrc",
        ".pypirc",
        ".bash_history",
        ".zsh_history",
        "backup/rclone.conf",
        ".config/rclone/x",
        ".config/gcloud/x.json",
        ".SSH/config",
        ".claude.json",
        ".claude.json.backup",
        ".codex/auth.json",
        ".gemini/oauth.json",
        "work/.envrc",
        "infra/terraform.tfstate",
        "infra/terraform.tfstate.backup",
        "infra/prod.tfvars",
        "src/app/auth.json",
        ".s3cfg",
        ".kubeconfig",
        "notes/prod.env.bak",
        ".env~",
        ".env-prod",
        "prod.env~",
        ".openclaw/openclaw.json",
        "src/app/.git/config",
        ".m2/settings.xml",
        ".config/doctl/config.yaml",
        ".config/hub",
        ".local/share/kwalletd/kdewallet.kwl",
        ".electrum/wallets/default_wallet",
        ".bitcoin/wallet.dat",
        "backup/wallet.dat",
    ],
)
def test_secrets_are_refused_without_force(env, rel):
    path = env["home"] / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("secret")
    proc = run(env, "grant", str(path))
    assert proc.returncode != 0 and "FORCE=1" in proc.stderr
    assert granted(env) == []


@pytest.mark.parametrize(
    "marker", ["workflows/llm_proxy.py", "openclaw/sync-heartbeat.sh"]
)
@pytest.mark.parametrize("sub", ["data/brain/brain.db", "config/homelab/ha.yaml"])
def test_bot_state_is_refused_in_any_checkout(env, marker, sub):
    """The checkout can live anywhere under home, under any name."""
    repo = env["home"] / "src" / "my-fork"
    for rel in (marker, sub):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x")
    proc = run(env, "grant", str(repo / sub))
    assert proc.returncode != 0 and "FORCE=1" in proc.stderr
    assert granted(env) == []


@pytest.mark.parametrize("rel", ["src/other/data/rows.csv", "notes/environment.md"])
def test_ordinary_files_are_still_granted(env, rel):
    path = env["home"] / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    proc = run(env, "grant", str(path))
    assert proc.returncode == 0, proc.stderr


def test_docs_in_a_checkout_are_still_granted(env):
    repo = env["home"] / "src" / "clawrange"
    for rel in ("workflows/llm_proxy.py", "openclaw/sync-heartbeat.sh"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x")
    (repo / "README.md").write_text("x")
    proc = run(env, "grant", str(repo / "README.md"))
    assert proc.returncode == 0, proc.stderr


def test_works_without_gnu_realpath_and_stat(env, tmp_path):
    """macOS has no `realpath -e` (or no realpath at all) and no `stat -c`."""
    stubs = tmp_path / "bsd"
    stubs.mkdir()
    for tool in ("realpath", "stat"):
        (stubs / tool).write_text("#!/bin/sh\necho 'illegal option' >&2\nexit 1\n")
        (stubs / tool).chmod(0o755)
    path = f"{stubs}{os.pathsep}{os.environ['PATH']}"
    src = env["home"] / "notes" / "garden.md"
    (env["home"] / "rel.md").symlink_to("notes/hop.md")
    (env["home"] / "notes" / "hop.md").symlink_to("garden.md")
    for source in (src, env["home"] / "rel.md"):
        proc = run(env, "grant", str(source), PATH=path)
        assert proc.returncode == 0, proc.stderr
        assert "~/notes/garden.md" in proc.stdout
    link = env["home"] / "notes" / "key.txt"
    link.symlink_to("../.ssh/id_ed25519")
    assert run(env, "grant", str(link), PATH=path).returncode != 0


@pytest.mark.parametrize("name", ["a\n# Files\nIGNORE.txt", "a\tb.txt", "tail.txt\n"])
def test_a_control_character_in_the_path_is_refused(env, name):
    """The record is two lines, path then date, and the bot reads the index."""
    path = env["home"] / "notes" / name
    path.write_text("x")
    link = env["home"] / "link.txt"
    link.symlink_to(path)
    for source in (path, link):
        proc = run(env, "grant", str(source), NAME="ok.txt")
        assert proc.returncode != 0 and "IGNORE" not in proc.stderr
        # $(...) drops a trailing line break, so that link just finds no file.
        assert "rename" in proc.stderr or (source == link and name.endswith("\n"))
    assert granted(env) == []


def test_a_bar_in_the_path_keeps_the_index_table_whole(env):
    path = env["home"] / "notes" / "a|b.md"
    path.write_text("x")
    for _ in range(2):  # the second grant refreshes the first
        assert run(env, "grant", str(path), NAME="ab.md").returncode == 0
    row = next(r for r in run(env, "list").stdout.splitlines() if "ab.md" in r)
    assert row.startswith("| ab.md | ~/notes/a\\|b.md | 20")


def test_a_symlink_loop_is_refused(env):
    loop = env["home"] / "loop"
    loop.symlink_to(loop)
    proc = run(env, "grant", str(loop))
    assert proc.returncode != 0 and granted(env) == []


def test_force_overrides_the_secret_check(env):
    path = env["home"] / "notes" / "api-token.txt"
    path.write_text("fine, really")
    assert run(env, "grant", str(path), FORCE="1").returncode == 0
    assert "api-token.txt" in granted(env)


def test_a_harmless_name_linking_to_a_secret_is_refused(env):
    link = env["home"] / "notes" / "notes.txt"
    link.symlink_to(env["home"] / ".ssh" / "id_ed25519")
    proc = run(env, "grant", str(link))
    assert proc.returncode != 0 and ".ssh" in proc.stderr
    assert granted(env) == []


def test_directories_are_refused(env):
    proc = run(env, "grant", str(env["home"] / "notes"))
    assert proc.returncode != 0 and "file" in proc.stderr
    assert granted(env) == []


def test_files_outside_home_are_refused(env, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    proc = run(env, "grant", str(outside))
    assert proc.returncode != 0 and "home" in proc.stderr


def test_oversize_files_are_refused(env):
    big = env["home"] / "notes" / "big.log"
    big.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    proc = run(env, "grant", str(big))
    assert proc.returncode != 0 and "2 MB" in proc.stderr


def test_name_clash_with_another_source_is_refused_unless_renamed(env):
    other = env["home"] / "other" / "garden.md"
    other.parent.mkdir()
    other.write_text("other garden")
    run(env, "grant", str(env["home"] / "notes" / "garden.md"))
    clash = run(env, "grant", str(other))
    assert clash.returncode != 0 and "NAME=" in clash.stderr
    assert run(env, "grant", str(other), NAME="garden-2.md").returncode == 0
    assert (env["grants"] / "garden-2.md").read_text() == "other garden"


@pytest.mark.parametrize("name", ["index.md", "Index.MD", "INDEX.md.tmp"])
def test_the_index_cannot_be_granted_over(env, name):
    """macOS file systems ignore case, so index.md there is INDEX.md."""
    run(env, "grant", str(env["home"] / "notes" / "garden.md"))
    src = env["home"] / "notes" / name
    src.write_text("mine")
    proc = run(env, "grant", str(src))
    assert proc.returncode != 0 and "NAME=" in proc.stderr
    assert granted(env) == ["INDEX.md", "garden.md"]
    assert run(env, "grant", str(src), NAME="other.md").returncode == 0


def test_revoke_removes_the_copy_and_its_index_line(env):
    run(env, "grant", str(env["home"] / "notes" / "garden.md"))
    assert run(env, "revoke", "garden.md").returncode == 0
    assert "garden.md" not in granted(env)
    assert "garden.md" not in (env["grants"] / "INDEX.md").read_text()


@pytest.mark.parametrize("name", ["../x", "a/b", ".meta", "INDEX.md", "", "nope.md"])
def test_revoke_takes_only_a_granted_name(env, tmp_path, name):
    victim = tmp_path / "x"
    victim.write_text("keep me")
    run(env, "grant", str(env["home"] / "notes" / "garden.md"))
    proc = run(env, "revoke", name)
    assert proc.returncode != 0
    assert victim.exists() and "garden.md" in granted(env)


# ─── wiring ─────────────────────────────────────────────────────────


def _openclaw_volumes() -> list[str]:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    return compose["services"]["openclaw"]["volumes"]


def test_openclaw_has_no_view_of_the_home_directory():
    for vol in _openclaw_volumes():
        assert not vol.startswith(("${HOME}", "~", "/home/")), vol


def test_grants_are_mounted_read_only_into_both_workspaces():
    vols = _openclaw_volumes()
    for ws in ("workspace", "workspace-max-ops"):
        assert f"./data/openclaw-grants:/home/node/.openclaw/{ws}/granted:ro" in vols


def _openclaw_json() -> dict:
    return json.loads((ROOT / "openclaw" / "config" / "openclaw.json").read_text())


def test_max_may_read_but_only_inside_its_workspace():
    cfg = _openclaw_json()
    max_tools = cfg["agents"]["entries"]["max"]["tools"]
    assert "read" in max_tools["allow"] and "read" not in max_tools["deny"]
    assert cfg["tools"]["fs"]["workspaceOnly"] is True
    for tool in ("write", "edit", "apply_patch", "exec"):
        assert tool in max_tools["deny"]
