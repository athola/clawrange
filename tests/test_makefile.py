"""Makefile targets that need .env values must load it themselves.

`make` does not read .env, so a target that renders a profile (which
resolves ${VAR} references) or calls the bearer-protected API silently
gets empty values unless the recipe sources it. These tests dry-run each
target and check that the .env load comes before the first command.
"""

import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

NEEDS_ENV = [
    ("persona", ["PROFILE=starter"]),
    ("profile", ["PROFILE=starter"]),
    ("persona-export", ["PROFILE=starter"]),
    ("tome-bridge", []),
    ("retrieval-eval-refresh", []),
    ("retrieval-eval-brain", []),
]


def _dry_run(target: str, args: list[str]) -> str:
    out = subprocess.run(
        ["make", "-n", "-C", ROOT, target, *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout


@pytest.mark.parametrize(("target", "args"), NEEDS_ENV)
def test_target_loads_env_before_running(target, args):
    script = _dry_run(target, args)
    assert ". ./.env" in script, f"make {target} never loads .env"
    assert script.index(". ./.env") < script.index("uv run"), (
        f"make {target} runs uv before loading .env"
    )


# WSL exports NAME=<hostname>, and FORCE or ALL can be left over in any shell.
# Only a value typed on the make command line may reach grant.sh.
STRAY = {"NAME": "stray-host", "FORCE": "1", "ALL": "1"}


@pytest.fixture
def grants(tmp_path):
    """Run real grant targets against a throwaway home and grants folder."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "api-token.txt").write_text("secret")
    (home / "a.md").write_text("a")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GRANTS_DIR": str(tmp_path / "grants"),
    }

    def make(*args, **extra):
        return subprocess.run(
            ["make", "-C", ROOT, *args],
            capture_output=True,
            text=True,
            env={**env, **extra},
        )

    return make, home, tmp_path / "grants"


def test_grant_targets_take_command_line_values(grants):
    make, home, folder = grants
    secret = f"P={home / 'api-token.txt'}"
    assert make("grant", secret, "NAME=n.md").returncode != 0
    assert make("grant", secret, "NAME=n.md", "FORCE=1").returncode == 0
    assert (folder / "n.md").is_file()
    assert make("grant", f"P={home / 'a.md'}").returncode == 0
    assert make("revoke", "NAME=n.md").returncode == 0
    assert not (folder / "n.md").exists() and (folder / "a.md").is_file()
    assert make("revoke", "ALL=1").returncode == 0
    assert not (folder / "a.md").exists()


def test_stray_variables_never_reach_grant_sh(grants):
    """Make passes its environment on, so the recipe must override a stray
    FORCE or ALL, not merely leave it unset."""
    make, home, folder = grants
    assert make("grant", f"P={home / 'a.md'}", **STRAY).returncode == 0
    assert (folder / "a.md").is_file()
    assert make("grant", f"P={home / 'api-token.txt'}", **STRAY).returncode != 0
    assert make("revoke", **STRAY).returncode != 0
    assert (folder / "a.md").is_file()


def test_persona_comment_sits_above_its_target():
    with open(os.path.join(ROOT, "Makefile")) as f:
        lines = f.read().splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("persona:"))
    assert "data/brain/brain.db is missing" in lines[at - 1]


def test_ci_and_make_run_every_arb_test():
    """_checkProfit is written, so neither may filter tests out again."""
    with open(os.path.join(ROOT, ".github", "workflows", "ci.yml")) as f:
        ci = f.read()
    local = _dry_run("arb-test", [])
    assert "forge test" in local
    assert '"$FOUNDRY_IMAGE" test -vv' in ci
    for flag in ("--no-match-contract", "--no-match-test", "--match-"):
        assert flag not in local
        assert flag not in ci


def test_arb_test_says_how_to_install_forge(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "make"):
        found = shutil.which(tool)
        assert found
        (bin_dir / tool).symlink_to(found)
    proc = subprocess.run(
        ["make", "-C", ROOT, "arb-test"],
        capture_output=True,
        text=True,
        env={"PATH": str(bin_dir), "HOME": str(tmp_path)},
    )
    assert proc.returncode != 0
    assert "getfoundry.sh" in proc.stderr


def _fake_docker(tmp_path, running: str) -> tuple[dict[str, str], str]:
    """A PATH whose docker logs each call and reports msp-workflows state."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    for tool in ("sh", "make", "grep", "mkdir", "cat"):
        found = shutil.which(tool)
        assert found
        (bin_dir / tool).symlink_to(found)
    docker = bin_dir / "docker"
    docker.write_text(
        f'#!/bin/sh\necho "$*" >> {log}\ncase "$1" in inspect) echo {running} ;; esac\n'
    )
    docker.chmod(0o755)
    return {"PATH": str(bin_dir), "HOME": str(tmp_path)}, str(log)


@pytest.mark.parametrize("running", ["false", ""])
def test_connector_start_refuses_without_workflows(tmp_path, running):
    """--no-deps would start the connector against nothing; refuse instead."""
    env, log = _fake_docker(tmp_path, running)
    proc = subprocess.run(
        ["make", "-C", ROOT, "connector-start"], capture_output=True, text=True, env=env
    )
    assert proc.returncode != 0
    assert "make start" in proc.stdout + proc.stderr
    with open(log) as f:
        calls = f.read()
    assert " up " not in calls


def test_stop_prod_also_removes_the_connector():
    """The connector runs from its own overlay, so `down` alone leaves it up."""
    out = _dry_run("stop-prod", [])
    lines = [ln for ln in out.splitlines() if ln.strip()]
    rm = next(i for i, ln in enumerate(lines) if "rm -f msp-connector" in ln)
    down = next(i for i, ln in enumerate(lines) if "compose" in ln and " down" in ln)
    assert rm < down


def test_connector_start_restarts_a_running_connector():
    """`up -d` leaves an unchanged container running, so a profile change
    would keep a stale tool list (review F1 on #58)."""
    out = _dry_run("connector-start", [])
    assert "--force-recreate" in out and "--no-deps connector" in out
