"""The suite runs inside the pre-push hook, where git sets GIT_DIR."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_variable_git_sets_for_a_hook_is_cleared():
    names = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert "GIT_INDEX_FILE" in names
    left = subprocess.run(
        [sys.executable, "-c", "import conftest, os; print(*os.environ)"],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], **dict.fromkeys(names, "x")},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert not set(names) & set(left)


def test_tests_never_touch_the_repository_a_hook_points_at(tmp_path):
    decoy = tmp_path / "decoy"
    subprocess.run(["git", "init", "-q", str(decoy)], check=True)
    config = decoy / ".git" / "config"
    before = config.read_text()
    env = {**os.environ, "GIT_DIR": str(decoy / ".git")}
    env.pop("PYTEST_XDIST_WORKER", None)
    proc = subprocess.run(
        [
            sys.executable,
            *("-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist"),
            *("tests/test_r69_ops_scripts.py", "-k", "deerflow_clone"),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout[-2000:]
    assert config.read_text() == before
