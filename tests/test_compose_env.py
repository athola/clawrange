"""Every operator-tunable HEARTBEAT_* setting the workflows code reads must
reach the container. docker-compose.yml passes variables one by one (never
env_file), so a tunable missing there is silently ignored when set in .env.
Paths and state files are container-internal and stay out."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
INTERNAL = re.compile(r"_(PATH|STATE)$")


def _code_vars() -> set[str]:
    found: set[str] = set()
    for path in (ROOT / "workflows").rglob("*.py"):
        if "tests" in path.parts:
            continue
        found |= set(re.findall(r"""["'](HEARTBEAT_[A-Z_]+)["']""", path.read_text()))
    return {v for v in found if not INTERNAL.search(v)}


def _compose_env() -> dict[str, str]:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    env = compose["services"]["workflows"]["environment"]
    pairs = (e.split("=", 1) for e in env) if isinstance(env, list) else env.items()
    return {k: v for k, v in pairs}


def test_heartbeat_tunables_reach_the_workflows_container():
    missing = sorted(_code_vars() - set(_compose_env()))
    assert not missing, f"not passed to workflows in docker-compose.yml: {missing}"


def _compose() -> dict:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text())


def test_homelab_settings_reach_workflows_but_never_openclaw():
    compose = _compose()
    names = {"HA_URL", "HA_TOKEN", "HOMELAB_KUMA_URL", "HOMELAB_CENSUS_URL"}
    names |= {"HOMELAB_CA_CERT", "HOMELAB_HA_LOCAL"}
    assert names <= set(_compose_env())
    openclaw_env = compose["services"]["openclaw"]["environment"]
    joined = "\n".join(openclaw_env)
    assert not any(name in joined for name in names)
    mounts = compose["services"]["workflows"]["volumes"]
    assert "./config/homelab:/config/homelab:ro" in mounts
    assert not any("homelab" in v for v in compose["services"]["openclaw"]["volumes"])


def test_census_network_is_internal_and_workflows_only():
    compose = _compose()
    net = compose["networks"]["homelab-census"]
    assert net["name"] == "clawrange-homelab"
    assert net["internal"] is True
    assert "homelab-census" in compose["services"]["workflows"]["networks"]
    assert "msp-network" in compose["services"]["workflows"]["networks"]
    assert compose["services"]["openclaw"]["networks"] == ["msp-network"]


def test_import_time_integer_tunables_never_get_an_empty_default():
    """digest.py and watchdog.py parse these at import; '' would crash boot."""
    env = _compose_env()
    for name in (
        "HEARTBEAT_DIGEST_MAX_LINES",
        "HEARTBEAT_DIGEST_MAX_MESSAGES",
        "HEARTBEAT_DIGEST_RESULT_LIMIT",
        "HEARTBEAT_WATCH_STALL_SECS",
        "HEARTBEAT_WATCH_REALERT_SECS",
        "HEARTBEAT_WATCH_ACTIVE",
    ):
        value = env.get(name, "")
        assert not value.endswith(":-}"), f"{name} has an empty default: {value}"


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that reads compose's ``!override`` / ``!reset`` tags."""


_ComposeLoader.add_constructor(
    "!override", lambda loader, node: loader.construct_sequence(node)
)
_ComposeLoader.add_constructor("!reset", lambda loader, node: None)


def test_prod_overlay_keeps_the_homelab_mount():
    # The prod overlay replaces the workflows volume list (!override), so a
    # mount added to the base file is silently dropped in prod unless it is
    # repeated here: no Kuma CA (TLS fails) and no ha-local.yaml.
    prod = yaml.load(
        (ROOT / "docker-compose.prod.yml").read_text(), Loader=_ComposeLoader
    )
    mounts = prod["services"]["workflows"]["volumes"]
    assert "./config/homelab:/config/homelab:ro" in mounts


def test_the_paid_balance_floor_reaches_workflows_and_is_never_empty():
    # llm_proxy parses it at import, so an empty value would crash boot.
    env = _compose_env()
    assert env["OPENROUTER_BALANCE_FLOOR"] == "${OPENROUTER_BALANCE_FLOOR:-10.0}"
    assert "OPENROUTER_BALANCE_FLOOR=" in (ROOT / ".env.example").read_text()


CONNECTOR = ROOT / "docker-compose.connector.yml"
# Set inside the container or for local development, never by the owner.
CONNECTOR_INTERNAL = {"CONNECTOR_HOST", "CONNECTOR_PORT", "CONNECTOR_DEV_NO_AUTH"}


def _env_reads(text: str) -> set[str]:
    return set(re.findall(r"""environ(?:\.get\(|\[)\s*["']([A-Z_]+)["']""", text))


def test_every_setting_the_connector_reads_reaches_it():
    """Unset, CONNECTOR_ALLOWED_GITHUB_IDS means "logins alone decide", so a
    dropped line would switch the account-id check off without a word."""
    reads: set[str] = set()
    for path in (ROOT / "connector").glob("*.py"):
        reads |= _env_reads(path.read_text())
    assert "CONNECTOR_ALLOWED_GITHUB_IDS" in reads
    service = yaml.safe_load(CONNECTOR.read_text())["services"]["connector"]
    passed = dict(e.split("=", 1) for e in service["environment"])
    assert not reads - CONNECTOR_INTERNAL - set(passed)
    for name, value in passed.items():
        if name != "WORKFLOWS_URL":
            assert value.startswith(f"${{{name}:"), name


def test_env_example_names_every_setting_the_owner_can_change():
    template = (ROOT / ".env.example").read_text()
    used = _env_reads((ROOT / "scripts" / "claude_bridge.py").read_text())
    for path in ROOT.glob("docker-compose*.yml"):
        used |= set(re.findall(r"\$\{([A-Z_]+)", path.read_text()))
    # Worked out by make connector-start, and a word in a comment.
    used -= {"CONNECTOR_USER", "VAR"}
    named = set(re.findall(r"^#? *([A-Z_]+)=", template, re.M))
    assert not used - named
