"""Makefile, hooks, secret scanning and CI: fixes from the PR #69 review."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


# ─── Makefile ─────────────────────────────────────────────────────


@pytest.fixture
def make(tmp_path):
    """Run a make target in a temp dir whose uv and scripts only log argv."""
    bin_dir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    work = tmp_path / "work"
    (work / "scripts" / "tests").mkdir(parents=True)
    bin_dir.mkdir()
    body = f'#!/bin/sh\nfor a in "$@"; do printf "[%s]\\n" "$a"; done >> "{log}"\n'
    for path in (
        bin_dir / "uv",
        work / "scripts" / "grant.sh",
        work / "scripts" / "tests" / "research.sh",
    ):
        path.write_text(body)
        path.chmod(0o755)
    shutil.copy(ROOT / "scripts" / "check_env.sh", work / "scripts" / "check_env.sh")

    def run(*args: str, **env: str):
        proc = subprocess.run(
            ["make", "-s", "-f", str(ROOT / "Makefile"), *args],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", **env},
        )
        return proc, log.read_text() if log.exists() else ""

    return run, work


HOSTILE = [
    'a"; touch PWNED; "b.md',
    "$(touch PWNED).md",
    "`touch PWNED`.md",
    "$(shell touch PWNED).md",
    "price $5.md",
]


@pytest.mark.parametrize("value", HOSTILE)
@pytest.mark.parametrize("source", ["command line", "environment"])
@pytest.mark.parametrize(
    ("target", "var"), [("grant", "P"), ("test-research", "TOPIC")]
)
def test_make_hands_over_the_text_it_was_given(make, target, var, source, value):
    run, work = make
    if source == "command line":
        proc, argv = run(target, f"{var}={value}")
    else:
        proc, argv = run(target, **{var: value})
    assert proc.returncode == 0, proc.stderr
    assert f"[{value}]" in argv
    assert not (work / "PWNED").exists()


@pytest.mark.parametrize("value", HOSTILE)
def test_make_revoke_never_runs_text_in_the_name(make, value):
    run, work = make
    _, argv = run("revoke", f"NAME={value}")
    assert f"[{value}]" in argv
    assert not (work / "PWNED").exists()
    run("grant", "P=a.md", f"NAME={value}")
    assert not (work / "PWNED").exists()


@pytest.mark.parametrize("value", [*HOSTILE, "a/../b", "x&y"])
@pytest.mark.parametrize("target", ["persona", "profile", "persona-export"])
def test_make_refuses_a_profile_that_is_not_a_name(make, target, value):
    run, work = make
    (work / ".env").write_text("CLAWRANGE_PROFILE=old\n")
    proc, argv = run(target, f"PROFILE={value}")
    assert proc.returncode != 0 and argv == ""
    assert not (work / "PWNED").exists()
    assert (work / ".env").read_text() == "CLAWRANGE_PROFILE=old\n"


def test_make_profile_still_renders_and_sets_env(make):
    run, work = make
    (work / ".env").write_text("A=1\nCLAWRANGE_PROFILE=old\nPROFILE=stray\n")
    proc, argv = run("profile", "PROFILE=lead-crm.v2_x")
    assert proc.returncode == 0, proc.stderr
    assert "[lead-crm.v2_x]" in argv
    assert "CLAWRANGE_PROFILE=lead-crm.v2_x\n" in (work / ".env").read_text()
    assert run("persona-export")[0].returncode != 0  # no PROFILE: usage


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("KEY=secret", "KEY=secret\nCLAWRANGE_PROFILE=starter\n"),
        ("KEY=secret\n", "KEY=secret\nCLAWRANGE_PROFILE=starter\n"),
        ("", "CLAWRANGE_PROFILE=starter\n"),
    ],
)
def test_make_profile_adds_a_line_of_its_own(make, before, after):
    run, work = make
    (work / ".env").write_text(before)
    assert run("profile", "PROFILE=starter")[0].returncode == 0
    assert (work / ".env").read_text() == after


@pytest.mark.parametrize("target", ["tome-bridge", "tome-bridge-watch"])
@pytest.mark.parametrize(
    ("line", "env", "base"),
    [
        ("WORKFLOWS_PORT=5700", {}, "http://localhost:5700"),
        ("", {}, "http://localhost:5678"),
        ("WORKFLOWS_PORT=5700", {"WORKFLOWS_BASE": "http://box:1"}, "http://box:1"),
    ],
)
def test_make_tome_bridge_asks_the_port_env_names(make, target, line, env, base):
    """Another port would hand the proxy token to whatever listens there."""
    run, work = make
    seen = work / "seen"
    uv = work.parent / "bin" / "uv"
    uv.write_text(f'#!/bin/sh\necho "$WORKFLOWS_BASE $SECRET" > "{seen}"\n')
    (work / ".env").write_text(f"PROXY_AUTH_TOKEN=t\nSECRET=s\n{line}\n")
    proc, _ = run(target, **env)
    assert proc.returncode == 0, proc.stderr
    assert seen.read_text() == f"{base} \n"


@pytest.mark.parametrize(
    "target", ["persona", "profile", "persona-export", "tome-bridge", "claude-bridge"]
)
def test_make_stops_on_an_env_value_the_shell_would_cut(make, target):
    """`make persona` used to render without the name and exit 0."""
    run, work = make
    env = "PROXY_AUTH_TOKEN=t\nCLAUDE_BRIDGE_TOKEN=t\nOPERATOR_NAME=Jane Doe\n"
    (work / ".env").write_text(env)
    proc, argv = run(target, "PROFILE=starter")
    assert proc.returncode != 0 and argv == ""
    assert "line 3: OPERATOR_NAME" in proc.stderr and "Doe" not in proc.stderr
    assert (work / ".env").read_text() == env


def test_env_example_quotes_the_values_that_hold_words():
    text = (ROOT / ".env.example").read_text()
    for name in ("OPERATOR_NAME", "OPERATOR_ORG", "OPERATOR_LOCATION"):
        assert f'\n{name}=""\n' in text
    assert '\nHOMELAB_CURRENT_SETUP=""\n' in text


def test_make_persona_demo_takes_a_profile_or_the_default(make):
    run, _ = make
    assert "[chief-of-staff]" in run("persona-demo")[1]
    assert "[acme]" in run("persona-demo", "PROFILE=acme")[1]


def test_setup_creates_a_private_env_file(make):
    run, work = make
    shutil.copy(ROOT / ".env.example", work / ".env.example")
    (work / ".env.example").chmod(0o644)
    old = os.umask(0o022)
    try:
        proc, _ = run(".env")
    finally:
        os.umask(old)
    assert proc.returncode == 0, proc.stderr
    assert (work / ".env").stat().st_mode & 0o777 == 0o600
    text = (work / ".env").read_text()
    names = ("OPENCLAW_GATEWAY_TOKEN", "PROXY_AUTH_TOKEN")
    tokens = [re.search(rf"^{n}=(\w{{30,}})$", text, re.M) for n in names]
    assert all(tokens) and len({t[1] for t in tokens if t}) == 2
    # Nothing but the two tokens differs from the template.
    for token in tokens:
        assert token
        text = text.replace(token[1], "")
    assert text == (ROOT / ".env.example").read_text()


def test_setup_never_touches_a_token_that_is_set(make):
    run, work = make
    (work / ".env.example").write_text("PROXY_AUTH_TOKEN=\n")
    (work / ".env").write_text("PROXY_AUTH_TOKEN=mine\n")
    os.utime(work / ".env", (1, 1))  # older than the template
    assert run(".env")[0].returncode == 0
    assert (work / ".env").read_text() == "PROXY_AUTH_TOKEN=mine\n"
    (work / ".env").rename(work / "old.env")
    (work / ".env.example").write_text("PROXY_AUTH_TOKEN=theirs\n")
    assert run(".env")[0].returncode == 0
    assert (work / ".env").read_text() == "PROXY_AUTH_TOKEN=theirs\n"


@pytest.mark.parametrize(
    ("value", "word"),
    [("", "WARN"), ("testbed-token-change-me", "WARN"), ("a-real-one", "OK")],
)
def test_env_check_reports_a_missing_gateway_token(make, value, word):
    run, work = make
    (work / ".env").write_text(
        f"OPENROUTER_API_KEY=x\nOPENCLAW_GATEWAY_TOKEN={value}\n"
    )
    proc, _ = run("env-check")
    assert f"{word}: OPENCLAW_GATEWAY_TOKEN" in proc.stdout


@pytest.mark.parametrize(
    ("line", "word"),
    [
        ("", "WARN"),
        ("PROXY_AUTH_TOKEN=\n", "WARN"),
        ('PROXY_AUTH_TOKEN=""\n', "WARN"),
        ("PROXY_AUTH_TOKEN=generate-a-token-here\n", "WARN"),
        ("PROXY_AUTH_TOKEN='a-real-one'\n", "OK"),
    ],
)
def test_env_check_reports_the_token_make_start_requires(make, line, word):
    run, work = make
    (work / ".env").write_text(f"OPENROUTER_API_KEY=x\n{line}")
    proc, _ = run("env-check")
    assert f"{word}: PROXY_AUTH_TOKEN" in proc.stdout
    assert "a-real-one" not in proc.stdout + proc.stderr


# ─── Pre-commit hooks ─────────────────────────────────────────────


def _hook(hook_id: str) -> dict:
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    return next(h for r in config["repos"] for h in r["hooks"] if h["id"] == hook_id)


@pytest.mark.parametrize(
    ("path", "blocked"),
    [
        (".env", True),
        ("flasharb/.env", True),
        (".env.bak", True),
        ("openclaw/soul.md", True),
        ("openclaw/soul-ops.md", True),
        ("openclaw/identity.md", True),
        ("config/profiles/local-me/profile.yaml", True),
        ("config/homelab/ha-local.yaml", True),
        (".env.example", False),
        ("flasharb/.env.example", False),
        ("config/homelab/README.md", False),
        ("workflows/persona_templates/identity.template.md", False),
        ("workflows/persona.py", False),
    ],
)
def test_private_files_cannot_be_committed(path, blocked):
    assert bool(re.search(_hook("forbid-operator-private")["files"], path)) is blocked


def test_no_tracked_file_trips_the_private_guard():
    files = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    pattern = _hook("forbid-operator-private")["files"]
    assert not [f for f in files if re.search(pattern, f)]


def test_the_telegram_id_hook_matches_json_over_several_lines():
    hook = _hook("forbid-hardcoded-telegram-id")
    assert "--multiline" in hook["args"]
    # pygrep's --multiline: the whole file, with DOTALL and MULTILINE.
    pattern = re.compile(hook["entry"].encode(), re.MULTILINE | re.DOTALL)
    assert pattern.search(b'{"allowFrom": [\n  "123456789"\n]}')
    shipped = (ROOT / "openclaw" / "config" / "openclaw.json").read_bytes()
    assert not pattern.search(shipped)


# ─── gitleaks ─────────────────────────────────────────────────────


@pytest.mark.skipif(
    shutil.which("gitleaks") is None and not os.environ.get("CI"),
    reason="gitleaks missing",
)
def test_a_real_key_in_env_example_is_found(tmp_path):
    shutil.copy(ROOT / ".env.example", tmp_path / ".env.example")

    def leaks() -> int:
        return subprocess.run(
            ["gitleaks", "detect", "--no-git", "--redact", "-s", str(tmp_path)]
            + ["-c", str(ROOT / ".gitleaks.toml")],
            capture_output=True,
            check=False,
        ).returncode

    assert leaks() == 0
    # Pasted over the placeholder, as a hurried owner would.
    path = tmp_path / ".env.example"
    # In pieces: CI refuses any file with text that starts like a real key.
    prefix = "sk-or-" + "v1-"
    placeholder = prefix + "your-key-here"
    fake = prefix + "9f3c71e2b8a64d05" + "c7e1f29a3b8d4c6075e2f1a9b3c8d7e6"
    text = path.read_text()
    assert placeholder in text
    path.write_text(text.replace(placeholder, fake))
    assert leaks() != 0


# ─── CI and compose ───────────────────────────────────────────────


def _ci() -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())


def test_ci_runs_the_tools_the_commit_gate_pins():
    """A pin of its own in CI would drift from the one the hooks use."""
    hooks = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())["repos"]
    rev = next(r["rev"] for r in hooks if r["repo"].endswith("/gitleaks"))
    job = _ci()["jobs"]["python-tests"]
    step = next(s for s in job["steps"] if s.get("name") == "Install gitleaks")
    assert step["env"]["GITLEAKS_VERSION"] == rev.removeprefix("v")
    assert re.fullmatch(r"[0-9a-f]{64}", step["env"]["GITLEAKS_SHA256"])
    assert "sha256sum -c" in step["run"]
    runs = "\n".join(s.get("run", "") for s in job["steps"])
    assert "uv run pre-commit run" in runs and "pre-commit==" not in runs


def test_make_lint_reads_every_shell_script():
    """The commit hook and CI do, so a gap here only delays the refusal."""
    recipe = (ROOT / "Makefile").read_text().split("\nlint:")[1].split("\nformat:")[0]
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "*.sh"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert tracked
    for folder in {str(Path(f).parent) for f in tracked}:
        assert f" {folder}/*.sh" in recipe, folder


def test_ci_token_can_only_read_and_is_not_left_in_the_checkout():
    ci = _ci()
    scopes = [ci["permissions"]]
    scopes += [j["permissions"] for j in ci["jobs"].values() if "permissions" in j]
    assert all(level == "read" for scope in scopes for level in scope.values())
    checkouts = [
        step
        for job in ci["jobs"].values()
        for step in job["steps"]
        if "actions/checkout" in step.get("uses", "")
    ]
    assert checkouts
    for step in checkouts:
        assert step["with"]["persist-credentials"] is False


def test_every_compose_file_is_validated_in_ci_and_before_a_commit():
    recipe = subprocess.run(
        ["make", "-n", "-C", str(ROOT), "compose-check"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    runs = [s.get("run", "") for s in _ci()["jobs"]["lint"]["steps"]]
    assert any("make compose-check" in run for run in runs)
    hook = _hook("compose-check")
    assert hook["entry"] == "make compose-check"
    for path in ROOT.glob("docker-compose*.yml"):
        assert path.name in recipe
        assert re.search(hook["files"], path.name)


# ─── README ───────────────────────────────────────────────────────


def test_readme_lists_every_make_target_and_counts_the_generators():
    readme = (ROOT / "README.md").read_text()
    listed = set(re.findall(r"`([a-z0-9-]+)`", readme.split("## Make Targets")[1]))
    makefile = (ROOT / "Makefile").read_text()
    targets = set(re.findall(r"^([a-z0-9-]+):.*##", makefile, re.M)) - {"help"}
    assert listed == targets
    source = (ROOT / "workflows" / "generators" / "__init__.py").read_text()
    registry = source.split("\nGENERATORS")[1].split("\n}")[0]
    count = len(re.findall(r'^    "', registry, re.M))
    assert f"{count} kinds of job" in readme
