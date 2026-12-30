"""Lifecycle and smoke-test scripts: fixes from the PR #69 review.

Every script runs against a temp tree with a PATH holding only stubs and the
few real tools it needs, so a missing stub fails instead of reaching the
host's docker, apt-get, ufw or tailscale.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
REAL_TOOLS = (
    "bash sh env cat cp mv mkdir mktemp date sed grep head tail tr cut dirname "
    "basename sleep printf chmod rm python3 git ls sort wc openssl xargs awk"
).split()


class Host:
    """A temp repo and a closed PATH; ``calls`` is what the stubs were asked."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "repo"
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "calls.log"
        self.env: dict[str, str] = {}
        self.root.mkdir()
        self.bin.mkdir()
        for tool in REAL_TOOLS:
            found = shutil.which(tool)
            if found:
                (self.bin / tool).symlink_to(found)

    def stub(self, name: str, body: str = "exit 0\n") -> None:
        path = self.bin / name
        path.unlink(missing_ok=True)
        path.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\n{body}')
        path.chmod(0o755)

    def add(self, *rel: str) -> None:
        for name in rel:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, self.root / name)

    def run(self, script: str, *args: str, **env: str):
        return subprocess.run(
            ["bash", str(self.root / script), *args],
            capture_output=True,
            text=True,
            env={"PATH": str(self.bin), "HOME": str(self.root), **self.env, **env},
            check=False,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )

    @property
    def calls(self) -> str:
        return self.log.read_text() if self.log.exists() else ""


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


# ─── setup_gateway.sh ─────────────────────────────────────────────


@pytest.fixture
def gateway(host):
    host.add("scripts/setup_gateway.sh")
    host.stub("id", "echo 0\n")
    for tool in ("apt-get", "ufw", "ping", "curl", "caddy", "chown", "gpg", "tee"):
        host.stub(tool)
    host.stub("tailscale", '[ "$1" = ip ] && echo 100.64.0.2\nexit 0\n')
    etc = host.root / "etc"
    etc.mkdir()
    host.env = {
        "NODE_TAILSCALE_IP": "100.64.0.9",
        "CADDYFILE": str(etc / "Caddyfile"),
        "CADDY_LOG_DIR": str(host.root / "log"),
    }
    return host, etc / "Caddyfile"


def _backups(caddyfile: Path) -> list[str]:
    return sorted(p.read_text() for p in caddyfile.parent.glob("Caddyfile.bak*"))


CONFIGURED = "ai.example.com {\n    reverse_proxy 100.64.0.9:3000\n}\n"


def test_gateway_first_run_writes_the_template(gateway):
    host, caddyfile = gateway
    proc = host.run("scripts/setup_gateway.sh")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    text = caddyfile.read_text()
    assert "\nYOUR_DOMAIN {" in text and "100.64.0.9:3000" in text
    assert "PLACEHOLDER" not in text
    # The template must not promise a limit Caddy is not applying.
    assert "20 requests per second" not in text
    assert _backups(caddyfile) == []


def test_gateway_rerun_leaves_a_configured_caddyfile_alone(gateway):
    host, caddyfile = gateway
    caddyfile.write_text(CONFIGURED)
    for _ in range(2):
        proc = host.run("scripts/setup_gateway.sh")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert caddyfile.read_text() == CONFIGURED
    assert "already configured" in proc.stdout


def test_gateway_rerun_keeps_a_template_the_owner_filled_in(gateway):
    """Only the site line changes; YOUR_DOMAIN stays in the comments."""
    host, caddyfile = gateway
    host.run("scripts/setup_gateway.sh")
    filled = caddyfile.read_text().replace("\nYOUR_DOMAIN {", "\nai.example.com {")
    assert "YOUR_DOMAIN" in filled
    caddyfile.write_text(filled)
    host.run("scripts/setup_gateway.sh")
    assert caddyfile.read_text() == filled


PACKAGE_DEFAULT = (
    "# The Caddyfile is an easy way to configure your Caddy web server.\n"
    ":80 {\n\t# Set this path to your site's directory.\n"
    "\troot * /usr/share/caddy\n\n\tfile_server\n}\n"
)


def test_gateway_replaces_the_package_default_and_keeps_every_backup(gateway):
    host, caddyfile = gateway
    caddyfile.write_text(PACKAGE_DEFAULT)
    host.run("scripts/setup_gateway.sh")
    first = caddyfile.read_text()
    assert "\nYOUR_DOMAIN {" in first
    host.run("scripts/setup_gateway.sh", NODE_TAILSCALE_IP="100.64.0.8")
    assert "100.64.0.8:3000" in caddyfile.read_text()
    assert _backups(caddyfile) == sorted([PACKAGE_DEFAULT, first])


# ─── start.sh ─────────────────────────────────────────────────────

ENV = (
    "OPENROUTER_API_KEY=sk-test\nPROXY_AUTH_TOKEN=a-real-token\n"
    "OPENCLAW_GATEWAY_TOKEN=a-real-gateway-token\n"
)


@pytest.fixture
def start(host):
    host.add("scripts/start.sh", "scripts/check_env.sh", "deerflow/config.yaml")
    (host.root / ".env").write_text(ENV)
    (host.root / "openclaw").mkdir()
    (host.root / "openclaw" / "soul.md").write_text("persona\n")
    host.stub("docker")
    host.stub("curl", 'echo \'{"status":"ok","problems":[]}\'\n')
    host.stub("sleep")
    return host


@pytest.mark.parametrize("value", ["", "testbed-token-change-me"])
def test_start_refuses_an_example_gateway_token(start, value):
    env = ENV.replace("a-real-gateway-token", value)
    (start.root / ".env").write_text(env)
    proc = start.run("scripts/start.sh")
    assert proc.returncode != 0
    assert "OPENCLAW_GATEWAY_TOKEN" in proc.stdout + proc.stderr
    assert "compose up" not in start.calls


def test_env_example_ships_no_gateway_token():
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert "OPENCLAW_GATEWAY_TOKEN=" in lines


def test_start_says_when_workflows_is_degraded(start):
    body = '{"status":"degraded","problems":["scheduler","profile"],"brain":{}}'
    start.stub("curl", f"echo '{body}'\n")
    proc = start.run("scripts/start.sh")
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "degraded" in out and "scheduler" in out and "profile" in out
    assert "Stack is healthy" not in out


def test_start_reports_a_healthy_stack(start):
    proc = start.run("scripts/start.sh")
    assert proc.returncode == 0 and "Stack is healthy" in proc.stdout


def test_start_refuses_an_unquoted_space_and_names_the_line(start):
    (start.root / ".env").write_text(ENV + "OPERATOR_NAME=Jane Doe\n")
    proc = start.run("scripts/start.sh")
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0
    assert "line 4: OPERATOR_NAME" in out and "quotes" in out
    assert "Doe" not in out and "compose up" not in start.calls


def test_start_takes_the_quoted_form(start):
    (start.root / ".env").write_text(ENV + "OPERATOR_NAME='Jane Doe'\n")
    assert start.run("scripts/start.sh").returncode == 0


@pytest.fixture
def deerflow(start, tmp_path):
    """An upstream with two commits, reached through git's insteadOf."""
    upstream = tmp_path / "upstream"
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }

    def git(*args):
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True, env=env
        ).stdout.strip()

    git("init", "-q", str(upstream))
    git("-C", str(upstream), "config", "uploadpack.allowAnySHA1InWant", "true")
    (upstream / "docker").mkdir()
    (upstream / "docker" / "docker-compose.yaml").write_text("services: {}\n")
    (upstream / "scripts").mkdir()
    deploy = upstream / "scripts" / "deploy.sh"
    deploy.write_text("#!/bin/sh\nexit 0\n")
    deploy.chmod(0o755)
    refs = []
    for version in ("one", "two"):
        (upstream / "VERSION").write_text(version)
        git("-C", str(upstream), "add", "-A")
        git("-C", str(upstream), "commit", "-qm", version)
        refs.append(git("-C", str(upstream), "rev-parse", "HEAD"))
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[url "file://{upstream}"]\n'
        "\tinsteadOf = https://github.com/bytedance/deer-flow.git\n"
    )
    start.env["GIT_CONFIG_GLOBAL"] = str(config)
    return start, refs, upstream


def _version(host) -> str:
    return (host.root / "deer-flow" / "VERSION").read_text()


def test_start_moves_an_existing_deerflow_clone_to_the_wanted_ref(deerflow):
    host, (one, two), _ = deerflow
    args = ("scripts/start.sh", "--with-deerflow")
    proc = host.run(*args, DEERFLOW_REF=one)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _version(host) == "one"
    # Runtime data the containers wrote must survive the move.
    data = host.root / "deer-flow" / "backend" / ".deer-flow" / "state"
    data.parent.mkdir(parents=True)
    data.write_text("keep")
    proc = host.run(*args, DEERFLOW_REF=two)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _version(host) == "two" and data.read_text() == "keep"


def test_deerflow_gets_the_key_privately_and_stays_on_loopback(deerflow):
    host, (one, _), _ = deerflow
    args = ("scripts/start.sh", "--with-deerflow")
    assert host.run(*args, DEERFLOW_REF=one).returncode == 0
    written = [host.root / "deer-flow" / name for name in ("config.yaml", ".env")]
    # A file from an older start keeps its mode when it is only written to.
    for path in written:
        path.chmod(0o644)
    assert host.run(*args, DEERFLOW_REF=one).returncode == 0
    assert [path.stat().st_mode & 0o777 for path in written] == [0o600, 0o600]
    config, env = (path.read_text() for path in written)
    assert "sk-test" in config and "$OPENROUTER_API_KEY" not in config
    assert "OPENAI_API_KEY=sk-test" in env.splitlines()
    assert "BIND_HOST=127.0.0.1" in env.splitlines()


def test_start_needs_no_network_when_the_clone_is_at_the_ref(deerflow):
    host, (one, two), upstream = deerflow
    args = ("scripts/start.sh", "--with-deerflow")
    host.run(*args, DEERFLOW_REF=one)
    shutil.rmtree(upstream)
    assert host.run(*args, DEERFLOW_REF=one).returncode == 0
    proc = host.run(*args, DEERFLOW_REF=two)
    assert proc.returncode != 0
    assert f"DEERFLOW_REF={one}" in proc.stderr
    assert _version(host) == "one"


def test_start_never_runs_git_in_the_parent_repo(deerflow):
    """A deer-flow/ with no .git would make git act on ClawRange itself."""
    host, (one, _), _ = deerflow
    subprocess.run(["git", "init", "-q", str(host.root)], check=True)
    (host.root / "deer-flow" / "docker").mkdir(parents=True)
    (host.root / "deer-flow" / "docker" / "docker-compose.yaml").write_text("x: 1\n")
    (host.root / "deer-flow" / "scripts").mkdir()
    deploy = host.root / "deer-flow" / "scripts" / "deploy.sh"
    deploy.write_text("#!/bin/sh\nexit 0\n")
    deploy.chmod(0o755)
    proc = host.run("scripts/start.sh", "--with-deerflow", DEERFLOW_REF=one)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "not a git clone" in proc.stderr
    assert not (host.root / ".git" / "FETCH_HEAD").exists()


@pytest.mark.parametrize(
    ("error", "shown"),
    [("endpoint with name df already exists in network msp", False), ("boom", True)],
)
def test_start_shows_a_failed_network_connect(deerflow, error, shown):
    host, (one, _), _ = deerflow
    host.stub(
        "docker",
        'case "$1" in ps) echo deer-flow-gateway ;;\n'
        f'network) echo "Error: {error}" >&2; exit 1 ;; esac\n',
    )
    proc = host.run("scripts/start.sh", "--with-deerflow", DEERFLOW_REF=one)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (error in proc.stderr) is shown


# ─── stop.sh and reset.sh ─────────────────────────────────────────


@pytest.fixture
def stop(host):
    host.add("scripts/stop.sh", "scripts/reset.sh")
    for name in ("stop.sh", "reset.sh"):
        (host.root / "scripts" / name).chmod(0o755)
    host.stub("docker")
    host.stub("rm")
    return host


DOCKER_DOWN = 'case "$1" in compose) echo "cannot reach daemon" >&2; exit 1 ;; esac\n'


@pytest.mark.parametrize("args", [(), ("--all",)])
def test_stop_fails_when_docker_does(stop, args):
    stop.stub("docker", DOCKER_DOWN)
    proc = stop.run("scripts/stop.sh", *args)
    assert proc.returncode != 0
    assert "cannot reach daemon" in proc.stderr
    assert "All services stopped" not in proc.stdout


def test_stop_still_stops_deerflow_and_reports_its_failure(stop):
    (stop.root / "deer-flow" / "docker").mkdir(parents=True)
    (stop.root / "deer-flow" / "docker" / "docker-compose.yaml").write_text("x: 1\n")
    (stop.root / "deer-flow" / "scripts").mkdir()
    deploy = stop.root / "deer-flow" / "scripts" / "deploy.sh"
    deploy.write_text(f'#!/bin/sh\necho "deploy $*" >> "{stop.log}"\nexit 1\n')
    deploy.chmod(0o755)
    proc = stop.run("scripts/stop.sh")
    assert "deploy down" in stop.calls
    assert proc.returncode != 0 and "All services stopped" not in proc.stdout


@pytest.fixture
def stop_with_deerflow(stop):
    """A DeerFlow clone whose own stop works."""
    (stop.root / "deer-flow" / "docker").mkdir(parents=True)
    (stop.root / "deer-flow" / "docker" / "docker-compose.yaml").write_text("x: 1\n")
    (stop.root / "deer-flow" / "scripts").mkdir()
    deploy = stop.root / "deer-flow" / "scripts" / "deploy.sh"
    deploy.write_text("#!/bin/sh\nexit 0\n")
    deploy.chmod(0o755)
    return stop


@pytest.mark.parametrize("broken", ["ls", "rm"])
def test_stop_all_fails_when_deerflow_volumes_stay(stop_with_deerflow, broken):
    host = stop_with_deerflow
    host.stub(
        "docker",
        'case "$1 $2" in\n'
        f'"volume {broken}") echo "volume trouble" >&2; exit 1 ;;\n'
        '"volume ls") echo df_one; echo df_two ;;\n'
        "esac\n",
    )
    proc = host.run("scripts/stop.sh", "--all")
    assert proc.returncode != 0 and "volume trouble" in proc.stderr
    assert "All services stopped" not in proc.stdout


@pytest.mark.parametrize("volumes", ["df_one df_two", ""])
def test_stop_all_removes_deerflow_volumes_if_there_are_any(
    stop_with_deerflow, volumes
):
    host = stop_with_deerflow
    listing = f'printf "%s\\n" {volumes}' if volumes else "true"
    host.stub("docker", f'case "$1 $2" in "volume ls") {listing} ;; esac\n')
    proc = host.run("scripts/stop.sh", "--all")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ("docker volume rm df_one df_two" in host.calls) is bool(volumes)
    assert ("volume rm" in host.calls) is bool(volumes)


def test_stop_succeeds_when_everything_stopped(stop):
    proc = stop.run("scripts/stop.sh")
    assert proc.returncode == 0 and "All services stopped." in proc.stdout


def test_reset_deletes_nothing_when_the_stop_failed(stop):
    stop.stub("docker", DOCKER_DOWN)
    (stop.root / "deer-flow").mkdir()
    proc = stop.run("scripts/reset.sh", "--force")
    assert proc.returncode != 0
    assert "nothing was deleted" in proc.stderr
    assert "rm -rf" not in stop.calls and "container prune" not in stop.calls


def test_reset_goes_on_after_a_clean_stop(stop):
    (stop.root / "deer-flow").mkdir()
    proc = stop.run("scripts/reset.sh", "--force")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "rm -rf deer-flow" in stop.calls and "container prune" in stop.calls


def test_reset_deletes_only_inside_the_project(stop):
    (stop.root / "deer-flow").mkdir()
    stop.run("scripts/reset.sh", "--force")
    removed = [c for c in stop.calls.splitlines() if c.startswith("rm ")]
    assert removed == ["rm -rf deer-flow"]


# ─── scripts/tests/workflows.sh ───────────────────────────────────


@pytest.fixture
def smoke(host):
    host.add(
        "scripts/tests/workflows.sh",
        "scripts/tests/deerflow.sh",
        "scripts/workflows_auth.sh",
        "scripts/deerflow_api.sh",
        "scripts/check_env.sh",
    )
    (host.root / ".env").write_text("PROXY_AUTH_TOKEN=a-real-token\n")
    return host


def _workflows_curl(crm: str) -> str:
    code = f"printf {crm}" if crm != "000" else "printf 000; exit 7"
    return (
        'case "$*" in\n'
        f"*healthz/crm*) {code} ;;\n"
        "*webhook/test*) echo received ;;\n"
        "*crm/query/run*) echo '{\"rows\": []}' ;;\n"
        "esac\n"
    )


@pytest.mark.parametrize(
    ("code", "ok", "word"),
    [
        ("200", True, "PASS: lead_lookup"),
        ("404", True, "SKIP"),
        ("503", False, "FAIL"),
        ("000", False, "FAIL"),
    ],
)
def test_only_a_missing_crm_route_skips_the_crm_tests(smoke, code, ok, word):
    smoke.stub("curl", _workflows_curl(code))
    proc = smoke.run("scripts/tests/workflows.sh")
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    assert word in proc.stdout
    if not ok:
        assert "SKIP" not in proc.stdout and code in proc.stdout


# ─── scripts/tests/openclaw.sh ────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "ok", "summary"),
    [
        ("PONG", True, "3 passed, 0 failed, 0 skipped"),
        ("Insufficient credits", True, "2 passed, 0 failed, 1 skipped"),
        ("I am fine", False, "2 passed, 1 failed, 0 skipped"),
    ],
)
def test_an_answer_about_an_empty_balance_is_not_a_pass(host, text, ok, summary):
    host.add("scripts/tests/openclaw.sh")
    host.stub("curl")
    reply = json.dumps({"result": {"payloads": [{"text": text}]}})
    host.stub("docker", f"echo '{reply}'\n")
    proc = host.run("scripts/tests/openclaw.sh")
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    assert summary in proc.stdout


# ─── scripts/tests/deerflow.sh ────────────────────────────────────

QUESTION = {
    "type": "human",
    "content": "What are three common causes of slow PostgreSQL queries?",
}


@pytest.mark.parametrize(
    ("reply", "ok"),
    [
        ({"messages": [QUESTION]}, False),
        ({"messages": [QUESTION, {"type": "ai", "content": ""}]}, False),
        ({"messages": [QUESTION, {"type": "ai", "content": "Missing index."}]}, True),
        (
            {
                "messages": [
                    QUESTION,
                    {"type": "ai", "content": [{"type": "text", "text": "No VACUUM"}]},
                ]
            },
            True,
        ),
        ({"detail": "slow PostgreSQL queries: internal error"}, False),
        ("not json, but it says postgres", False),
    ],
)
def test_deerflow_check_reads_only_the_answer(smoke, tmp_path, reply, ok):
    body = tmp_path / "reply.json"
    body.write_text(reply if isinstance(reply, str) else json.dumps(reply))
    smoke.stub(
        "curl",
        f'case "$*" in *runs/wait*) cat "{body}" ;; *) echo openrouter ;; esac\n',
    )
    proc = smoke.run("scripts/tests/deerflow.sh")
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr


def test_the_full_suite_uses_the_same_deerflow_check():
    text = (ROOT / "scripts" / "tests" / "all.sh").read_text()
    assert "deerflow_api.sh" in text and "df_answer" in text


# ─── Image builds, and the Claude connector across a restart ──────


def _docker(**answers: str) -> str:
    """A docker stub: ``connector`` is its State.Running, or empty when there
    is no such container; ``build`` is the exit status of a compose build;
    ``deerflow`` is the id of a running DeerFlow container."""
    connector, build = answers.get("connector", ""), answers.get("build", "0")
    deerflow = answers.get("deerflow", "")
    seen = f"echo {connector}" if connector else "exit 1"
    return (
        'case "$*" in\n'
        f"inspect*msp-connector) {seen} ;;\n"
        "inspect*msp-workflows) echo true ;;\n"
        f"compose*build*) exit {build} ;;\n"
        f"ps*project=deer-flow*) echo {deerflow} ;;\n"
        "esac\n"
    )


def test_start_builds_before_it_starts(start):
    assert start.run("scripts/start.sh").returncode == 0
    calls = start.calls.splitlines()
    assert calls.index("docker compose build") < calls.index("docker compose up -d")


def test_start_uses_the_old_image_when_the_build_fails(start):
    """The build needs the network; the stack it would replace does not."""
    start.stub("docker", _docker(build="1"))
    proc = start.run("scripts/start.sh")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "docker compose up -d" in start.calls
    assert "could not build" in proc.stderr and "last one built" in proc.stderr


def test_stop_says_when_it_removed_the_connector(stop):
    stop.stub("docker", _docker(connector="true"))
    proc = stop.run("scripts/stop.sh")
    assert "docker rm -f msp-connector" in stop.calls
    assert "make connector-start" in proc.stdout


def test_stop_does_not_mention_a_connector_that_was_not_there(stop):
    stop.stub("docker", _docker())
    assert "connector" not in stop.run("scripts/stop.sh").stdout.lower()


@pytest.fixture
def makefile(start):
    """The real Makefile and lifecycle scripts, docker and curl stubbed."""
    start.add("Makefile", "scripts/stop.sh")
    for name in ("start.sh", "stop.sh"):
        (start.root / "scripts" / name).chmod(0o755)
    for tool in ("make", "id"):
        found = shutil.which(tool)
        assert found
        (start.bin / tool).symlink_to(found)

    def make(*args: str, **env: str):
        return subprocess.run(
            ["make", "-C", str(start.root), *args],
            capture_output=True,
            text=True,
            env={"PATH": str(start.bin), "HOME": str(start.root), **env},
            check=False,
            timeout=60,
        )

    return start, make


CONNECTOR_UP = "up -d --force-recreate --no-deps connector"


@pytest.mark.parametrize(
    ("connector", "back"), [("true", True), ("false", False), ("", False)]
)
def test_restart_brings_back_only_a_running_connector(makefile, connector, back):
    host, make = makefile
    host.stub("docker", _docker(connector=connector))
    proc = make("restart")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = host.calls
    assert (CONNECTOR_UP in calls) is back
    assert calls.index("compose down") < calls.index("docker compose up -d")


def test_restart_brings_the_connector_back_when_openclaw_is_slow(makefile):
    host, make = makefile
    host.stub("docker", _docker(connector="true"))
    host.stub("curl", "exit 7\n")
    proc = make("restart")
    assert proc.returncode != 0
    assert CONNECTOR_UP in host.calls


@pytest.mark.parametrize("running", ["", "0a1b2c"])
def test_restart_brings_back_only_a_running_deerflow(makefile, deerflow, running):
    host, make = makefile
    _, (one, _), _ = deerflow
    host.stub("docker", _docker(deerflow=running))
    git = {"GIT_CONFIG_GLOBAL": host.env["GIT_CONFIG_GLOBAL"], "DEERFLOW_REF": one}
    proc = make("restart", **git)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ("Starting DeerFlow" in proc.stdout) is bool(running)


@pytest.mark.parametrize("up", [True, False])
def test_start_prod_reports_success_only_once_openclaw_answers(makefile, up):
    host, make = makefile
    if not up:
        host.stub("curl", 'case "$*" in *:3000/*) exit 7 ;; esac\necho "{}"\n')
    proc = make("start-prod")
    assert (proc.returncode == 0) is up, proc.stdout + proc.stderr
    assert ("Services bound to" in proc.stdout) is up
    # The wait must not start the dev stack over the production one.
    ups = [c for c in host.calls.splitlines() if " up -d" in c]
    assert len(ups) == 1 and "docker-compose.prod.yml" in ups[0]


def test_restart_reads_env_before_it_stops_anything(makefile):
    host, make = makefile
    (host.root / ".env").write_text(ENV + "OPERATOR_NAME=Jane Doe\n")
    proc = make("restart")
    assert proc.returncode != 0 and "OPERATOR_NAME" in proc.stderr
    assert "compose down" not in host.calls


@pytest.mark.parametrize(
    "line",
    ["PROXY_AUTH_TOKEN=", "OPENCLAW_GATEWAY_TOKEN=testbed-token-change-me"],
)
def test_restart_stops_nothing_when_start_would_refuse_a_token(makefile, line):
    host, make = makefile
    host.stub("docker", _docker(connector="true"))
    (host.root / ".env").write_text(ENV + line + "\n")
    proc = make("restart")
    assert proc.returncode != 0
    assert line.split("=")[0] in proc.stdout + proc.stderr
    assert "compose down" not in host.calls and "rm -f" not in host.calls


def test_connector_starts_on_the_old_image_when_the_build_fails(makefile):
    host, make = makefile
    host.stub("docker", _docker(build="1"))
    proc = make("connector-start")
    assert proc.returncode == 0, proc.stderr
    assert CONNECTOR_UP in host.calls and "could not build" in proc.stderr


def _connector_user(host, make, listing: str = "") -> str:
    """The user compose is given; ``listing`` replaces what ls prints."""
    seen = host.root / "user"
    if listing:
        host.stub("ls", f"printf '{listing}'\n")
    body = _docker() + f'echo "$CONNECTOR_USER" > "{seen}"\n'
    host.stub("docker", body)
    assert make("connector-start").returncode == 0
    return seen.read_text().strip()


def test_connector_runs_as_the_owner_of_its_folder(makefile):
    host, make = makefile
    assert _connector_user(host, make) == f"{os.getuid()}:{os.getgid()}"


FOLDER = "drwxr-xr-x 2 {0} {0} 4096 Dec 28 10:00 data/connector\\n"
SAVED = "-rw------- 1 {0} {0} 90 Dec 28 10:00 data/connector/oauth\\n"


@pytest.mark.parametrize(
    ("listing", "user"),
    [
        (FOLDER.format(1000), "1000:1000"),
        (FOLDER.format(501), "501:501"),
        # Opened to everyone as a workaround: the saved files are still 1000's.
        (FOLDER.format(1001) + SAVED.format(1000), "1000:1000"),
        (FOLDER.format(0), "1000:1000"),
    ],
)
def test_connector_keeps_reading_the_sign_ins_it_saved(makefile, listing, user):
    host, make = makefile
    assert _connector_user(host, make, listing) == user


def test_connector_compose_defaults_to_the_image_user():
    text = (ROOT / "docker-compose.connector.yml").read_text()
    assert 'user: "${CONNECTOR_USER:-1000:1000}"' in text


def test_stop_prod_says_when_it_removed_the_connector(makefile):
    host, make = makefile
    host.stub("docker", _docker(connector="true"))
    assert "make connector-start" in make("stop-prod").stdout
    host.stub("docker", _docker())
    assert "onnector" not in make("stop-prod").stdout


def test_clean_volumes_fails_when_docker_does(makefile):
    host, make = makefile
    host.stub("docker", DOCKER_DOWN)
    proc = make("clean-volumes")
    assert proc.returncode != 0
    assert "cannot reach daemon" in proc.stderr
    assert "removed." not in proc.stdout


def test_clean_volumes_says_it_stops_the_stack(makefile):
    _, make = makefile
    assert "stopped" in make("clean-volumes").stdout
    line = next(x for x in make("help").stdout.splitlines() if "clean-volumes" in x)
    assert "Stop" in line


# ─── The gateway's changed-address warning ────────────────────────


def test_gateway_warns_when_the_caddyfile_names_another_node(gateway):
    host, caddyfile = gateway
    caddyfile.write_text(CONFIGURED)
    assert "does not mention" not in host.run("scripts/setup_gateway.sh").stdout
    proc = host.run("scripts/setup_gateway.sh", NODE_TAILSCALE_IP="100.64.0.8")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "does not mention 100.64.0.8" in proc.stdout
    assert caddyfile.read_text() == CONFIGURED
