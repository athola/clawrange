"""Tenant profile loader — the declarative layer that owns the
tenant-specific surface (persona, seeds, connector wiring, CRM config).

A profile lives at ``config/profiles/<name>/profile.yaml``. The active
profile is chosen by the ``CLAWRANGE_PROFILE`` env var (default
``starter``), so a fresh clone configures behavior by editing YAML
rather than Python.

Named ``tenant_profile`` (not ``profile``) deliberately: a top-level
module called ``profile`` would shadow the Python stdlib ``profile``.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from crm.query import coerce_params, find_template
from crm.sqlite_adapter import (
    LEAD_COLUMNS,
    OBJECTS,
    UNIQUE_LEAD_KEYS,
    check_template_sql,
)
from deals import load_targets

logger = logging.getLogger("clawrange.profile")

_ENV_RE = re.compile(r"\$\{([A-Z0-9_]+)\}")

# Primitive kinds the validator recognizes. The connector registry and CRM
# adapter factory are the runtime source of truth; these mirror them so a
# profile fails fast at load time instead of at first fire.
KNOWN_SOURCE_KINDS = {"http_csv", "login_scrape"}
KNOWN_SINK_KINDS = {"crm"}
KNOWN_TRANSFORM_KINDS = {"leads_clean", "passthrough"}
KNOWN_ADAPTERS = {"sqlite", "rest"}
KNOWN_AUTH_KINDS = {"none", "api_key", "bearer", "basic", "login_form"}
# Mirrors deal_sources.gather: a typo'd source fails at load, not at 08:30.
KNOWN_DEAL_SOURCE_KINDS = {"ebay", "slickdeals", "servethehome", "reddit"}
# Ledger books (TR-022). Paper trading never uses a ledger book: it has its
# own paper_events table (TR-023), validated by paper.models.
KNOWN_LEDGER_BOOKS = {"business"}
KNOWN_OUTREACH_CHANNELS = {"reddit", "hn", "github", "web"}
IDENTITY_FIELDS = {"name", "creature", "vibe", "emoji", "avatar"}
OPS_FIELDS = {"agent", "name"}
# OpenClaw agent ids name workspace directories (workspace-<id>).
_AGENT_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
EMOJI_MAX_LEN = 16


class ProfileError(ValueError):
    """Raised when a profile is missing, malformed, or internally inconsistent."""


def default_profiles_dir() -> Path:
    """Resolve the profiles base directory.

    Honors ``CLAWRANGE_PROFILES_DIR`` (used in containers where the repo
    root differs); otherwise defaults to ``<repo>/config/profiles`` relative
    to this file (``workflows/`` → repo root is its parent).
    """
    env = os.environ.get("CLAWRANGE_PROFILES_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "config" / "profiles"


def resolve_env(value: Any, env: dict[str, str] | None = None) -> Any:
    """Recursively substitute ``${VAR}`` tokens from ``env``.

    An unset or empty variable resolves to the empty string and logs a
    warning — matching the marketing scanners' graceful-degradation
    posture (a missing credential disables a feature, it does not crash
    boot).
    """
    if env is None:
        env = dict(os.environ)

    if isinstance(value, str):

        def _repl(m: re.Match) -> str:
            var = m.group(1)
            val = env.get(var, "")
            if val == "":
                logger.warning("profile: unresolved env var ${%s} -> ''", var)
            return val

        return _ENV_RE.sub(_repl, value)
    if isinstance(value, dict):
        return {k: resolve_env(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_env(v, env) for v in value]
    return value


_PROFILE_NAME_RE = re.compile(r"[a-z0-9_-]+")


@dataclass
class Profile:
    """Parsed, env-resolved tenant profile."""

    name: str
    raw: dict

    @property
    def assistant(self) -> dict:
        return self.raw.get("assistant") or {}

    @property
    def seeds(self) -> dict:
        return self.raw.get("seeds") or {}

    @property
    def projects(self) -> list[dict]:
        return self.seeds.get("projects") or []

    @property
    def schedules(self) -> list[dict]:
        return self.seeds.get("schedules") or []

    @property
    def connectors(self) -> list[dict]:
        return self.raw.get("connectors") or []

    @property
    def crm(self) -> dict | None:
        return self.raw.get("crm")

    @property
    def homelab(self) -> dict | None:
        return self.raw.get("homelab")

    def connector(self, connector_id: str) -> dict | None:
        for c in self.connectors:
            if c.get("id") == connector_id:
                return c
        return None

    def query_templates(self) -> list[dict]:
        return (self.crm or {}).get("query_templates") or []


def validate(
    profile: Profile,
    *,
    known_generator_kinds: set[str] | None = None,
) -> None:
    """Validate structural invariants. Raises ``ProfileError`` on any breach.

    An error means the service runs with no profile at all, so it is only for
    a setting that could never work. One that is merely ignored is logged.

    ``known_generator_kinds`` defaults to the live ``GENERATORS`` registry
    (lazy-imported to avoid an import cycle); tests pass an explicit set.
    """
    _validate_name(profile)
    live_registry = known_generator_kinds is None
    if known_generator_kinds is None:
        # Function-local on purpose: generators imports tenant_profile at
        # module level, so a top-level import here would be circular. The
        # `known_generator_kinds` parameter lets tests inject the registry
        # without importing generators at all.
        from generators import GENERATORS

        known_generator_kinds = set(GENERATORS)

    raw = profile.raw
    assistant = profile.assistant
    _validate_connectors(profile)
    _validate_identity(assistant.get("identity"))
    _validate_assistant_text(assistant)
    _validate_ops(assistant.get("ops"))
    _validate_crm(profile)
    _validate_timezone(assistant.get("timezone"))
    _validate_search_hygiene(assistant.get("search_hygiene"))
    _validate_scan_sources(raw)
    _validate_homelab_deals(raw.get("homelab_deals"))
    _validate_homelab(raw.get("homelab"))
    _validate_outreach(raw.get("outreach"))
    _validate_income_review(raw.get("income_review"))
    _validate_ledger(raw.get("ledger"))
    _validate_paper(raw.get("paper"))
    _validate_schedules(profile, known_generator_kinds, live_registry=live_registry)


def _validate_name(profile: Profile) -> None:
    raw = profile.raw
    if "profile" not in raw:
        raise ProfileError("profile is missing the required 'profile' key")
    if raw["profile"] != profile.name:
        raise ProfileError(
            f"profile key '{raw['profile']}' does not match directory "
            f"name '{profile.name}'"
        )


def _mapping(block: Any, where: str, allowed: set[str]) -> dict:
    """``block`` if it is a mapping with only ``allowed`` keys."""
    if not isinstance(block, dict):
        raise ProfileError(f"{where} must be a mapping")
    unknown = set(block) - allowed
    if unknown:
        raise ProfileError(
            f"{where} has unknown keys {sorted(map(str, unknown))} "
            f"(known: {sorted(allowed)})"
        )
    return block


def _positive(value: Any, where: str, kind: Any = int) -> None:
    # A bool is an int to Python.
    if isinstance(value, bool) or not isinstance(value, kind) or value <= 0:
        noun = "integer" if kind is int else "number"
        raise ProfileError(f"{where} must be a positive {noun}, got {value!r}")


def _warn_repeated(what: str, names: list) -> None:
    for name in sorted({str(n) for n in names if names.count(n) > 1}):
        logger.warning("profile: %s '%s' is repeated; the first is used", what, name)


def _validate_connectors(profile: Profile) -> None:
    _warn_repeated("connector id", [c.get("id") for c in profile.connectors])
    for c in profile.connectors:
        src = c.get("source") or {}
        if src.get("kind") not in KNOWN_SOURCE_KINDS:
            raise ProfileError(
                f"connector '{c.get('id')}' has unknown source kind "
                f"'{src.get('kind')}' (known: {sorted(KNOWN_SOURCE_KINDS)})"
            )
        auth = (src.get("auth") or {}).get("kind", "none")
        if auth not in KNOWN_AUTH_KINDS:
            raise ProfileError(
                f"connector '{c.get('id')}' has unknown auth kind '{auth}'"
            )
        _validate_source_auth(c.get("id"), src, auth)
        _validate_static_auth(f"connector '{c.get('id')}' auth", src.get("auth"))
        transform = c.get("transform")
        if transform and transform.get("kind") not in KNOWN_TRANSFORM_KINDS:
            raise ProfileError(
                f"connector '{c.get('id')}' has unknown transform kind "
                f"'{transform.get('kind')}'"
            )
        sink = c.get("sink") or {}
        if sink.get("kind") not in KNOWN_SINK_KINDS:
            raise ProfileError(
                f"connector '{c.get('id')}' has unknown sink kind '{sink.get('kind')}'"
            )
        # get_adapter defaults to sqlite, which accepts one object and only
        # UNIQUE columns as upsert keys; anything else fails every sync.
        if ((profile.crm or {}).get("adapter") or "sqlite") == "sqlite":
            _validate_sqlite_sink(c.get("id"), sink)
            _warn_unstored_fields(c.get("id"), transform or {})


def _validate_identity(identity: Any) -> None:
    if identity is None:
        return
    _mapping(identity, "assistant.identity", IDENTITY_FIELDS)
    emoji = identity.get("emoji", "")
    if emoji and len(str(emoji)) > EMOJI_MAX_LEN:
        raise ProfileError("assistant.identity.emoji is too long")


def _validate_crm(profile: Profile) -> None:
    crm = profile.crm
    if crm is None:
        return
    adapter = crm.get("adapter")
    if adapter not in KNOWN_ADAPTERS:
        raise ProfileError(
            f"crm.adapter '{adapter}' is unknown (known: {sorted(KNOWN_ADAPTERS)})"
        )
    for template in profile.query_templates():
        _validate_query_template(template)
        _validate_template_runs(template, sql=adapter == "sqlite")
    _warn_repeated("crm template", [t["name"] for t in profile.query_templates()])
    if adapter == "rest":
        _validate_static_auth("crm.rest.auth", (crm.get("rest") or {}).get("auth"))
        _validate_rest_endpoints(profile)


def _validate_scan_sources(raw: dict) -> None:
    lists = raw.get("awesome_lists")
    if lists is not None and not (_is_str_list(lists) and all("/" in x for x in lists)):
        raise ProfileError("awesome_lists must be a list of owner/repo names")
    subs = (raw.get("reddit") or {}).get("default_subreddits")
    if subs is not None and not _is_str_list(subs):
        raise ProfileError("reddit.default_subreddits must be a list of names")


def _validate_schedules(
    profile: Profile, known_generator_kinds: set[str], *, live_registry: bool
) -> None:
    connector_ids = {c.get("id") for c in profile.connectors}
    _warn_repeated("schedule id", [s.get("id") for s in profile.schedules])
    for s in profile.schedules:
        catch_up = s.get("catch_up")
        if catch_up is not None and not isinstance(catch_up, bool):
            raise ProfileError(
                f"schedule '{s.get('id')}' catch_up must be true or false"
            )
        kind = s.get("kind")
        if kind not in known_generator_kinds:
            raise ProfileError(
                f"schedule '{s.get('id')}' has kind '{kind}' not in "
                f"GENERATORS ({sorted(known_generator_kinds)})"
            )
        kwargs = s.get("kwargs") or {}
        connector_ref = kwargs.get("connector")
        if connector_ref is not None and connector_ref not in connector_ids:
            raise ProfileError(
                f"schedule '{s.get('id')}' references undefined connector "
                f"'{connector_ref}'"
            )
        named = kwargs.get("profile_name")
        if named is not None and named != profile.name:
            # A copied profile that still names its source would file its
            # work under the wrong profile; omit it to use this directory.
            raise ProfileError(
                f"schedule '{s.get('id')}' kwargs.profile_name '{named}' is not "
                f"this profile ('{profile.name}'); omit it to default to this one"
            )
        if live_registry:
            # Same check the /sched API runs before persisting (cron syntax,
            # kwargs the generator accepts); the seed path never ran it.
            # Injected test kinds aren't real generators, so it needs the
            # live registry.
            from scheduler import validate_schedule

            try:
                validate_schedule(kind, s.get("cron") or "", s.get("kwargs"))
            except ValueError as exc:
                raise ProfileError(f"schedule '{s.get('id')}': {exc}") from exc
        if kind in CRM_SCHEDULE_KINDS:
            _validate_crm_schedule(profile, s)


def _validate_crm_schedule(profile: Profile, s: dict) -> None:
    if profile.crm is None:
        raise ProfileError(
            f"schedule '{s.get('id')}' ({s.get('kind')}) needs a crm block"
        )
    if s.get("kind") != "crm_digest":
        return
    if profile.crm.get("adapter") == "rest":
        logger.warning(
            "profile: schedule '%s' (crm_digest) will only report errors: the "
            "rest CRM runs no query templates",
            s.get("id"),
        )
    queries = (s.get("kwargs") or {}).get("queries") or []
    problems = []
    for name in queries:
        template = find_template(profile.query_templates(), name)
        if template is None:
            problems.append(f"names unknown crm template '{name}'")
            continue
        try:
            coerce_params(template, {})  # the digest gives no parameters
        except ValueError as exc:
            problems.append(f"cannot run crm template '{name}': {exc}")
    # The digest still sends the queries that work, and names the others.
    if problems and len(problems) == len(queries):
        raise ProfileError(f"schedule '{s.get('id')}' {'; '.join(problems)}")
    for problem in problems:
        logger.warning("profile: schedule '%s' %s", s.get("id"), problem)


def _validate_source_auth(cid: Any, src: dict, auth: str) -> None:
    """login_scrape needs a login_form; other sources can't use one.

    Checks structure only: ``${VAR}`` values resolve to "" before
    validation, and an unset credential means unconfigured, not invalid.
    """
    if src.get("kind") == "login_scrape":
        form = (src.get("auth") or {}).get("login_form")
        if auth != "login_form" or not isinstance(form, dict):
            raise ProfileError(
                f"connector '{cid}' login_scrape source needs auth.kind "
                "login_form with a login_form mapping"
            )
    elif auth == "login_form":
        raise ProfileError(
            f"connector '{cid}' auth kind login_form needs a login_scrape source"
        )


def _validate_static_auth(where: str, auth: dict | None) -> None:
    """``api_key: ${KEY}`` in place of ``{header, value}`` reads as text, and
    the header builder would fail on it at every request."""
    kind = (auth or {}).get("kind")
    if kind not in ("api_key", "basic"):
        return
    block = (auth or {}).get(kind)
    if block is not None and not isinstance(block, dict):
        fields = "header, value" if kind == "api_key" else "username, password"
        raise ProfileError(f"{where}.{kind} must be a mapping ({fields})")


def _validate_sqlite_sink(cid: Any, sink: dict) -> None:
    obj = sink.get("object", "leads")
    if obj not in OBJECTS:
        raise ProfileError(
            f"connector '{cid}' sink object '{obj}' is not supported by the "
            f"sqlite CRM (known: {sorted(OBJECTS)})"
        )
    key = sink.get("upsert_key", "email")
    if key not in UNIQUE_LEAD_KEYS:
        raise ProfileError(
            f"connector '{cid}' sink upsert_key '{key}' must be a unique lead "
            f"column (known: {sorted(UNIQUE_LEAD_KEYS)})"
        )


def _warn_unstored_fields(cid: Any, transform: dict) -> None:
    unknown = set((transform.get("mapping") or {}).values()) - set(LEAD_COLUMNS)
    if unknown:
        logger.warning(
            "profile: connector '%s' maps to %s, which the sqlite CRM does not "
            "store (known: %s)",
            cid,
            sorted(map(str, unknown)),
            sorted(LEAD_COLUMNS),
        )


_ENDPOINT_RE = re.compile(r"[A-Za-z]+ +\S+")


def _validate_rest_endpoints(profile: Profile) -> None:
    """``crm.rest.objects``: every endpoint reads "<METHOD> /path", and an
    object a connector writes to has the two that an upsert needs."""
    objects = ((profile.crm or {}).get("rest") or {}).get("objects") or {}
    for obj, actions in objects.items():
        for action, endpoint in (actions or {}).items():
            if endpoint and not (
                isinstance(endpoint, str) and _ENDPOINT_RE.fullmatch(endpoint)
            ):
                raise ProfileError(
                    f"crm.rest.objects.{obj}.{action} must be 'METHOD /path', "
                    f"got {endpoint!r}"
                )
        _validate_update_path(obj, (actions or {}).get("update"))
    if not objects:  # not configured yet, like an unset ${VAR}
        return
    for c in profile.connectors:
        obj = (c.get("sink") or {}).get("object", "leads")
        for action in ("create", "list"):
            if not (objects.get(obj) or {}).get(action):
                raise ProfileError(
                    f"connector '{c.get('id')}' needs a '{action}' endpoint in "
                    f"crm.rest.objects.{obj}"
                )


def _validate_update_path(obj: Any, endpoint: str | None) -> None:
    """The adapter fills in ``{id}`` and nothing else."""
    try:
        (endpoint or "").format(id="1")
    except (LookupError, ValueError, AttributeError) as exc:
        raise ProfileError(
            f"crm.rest.objects.{obj}.update may hold {{id}} as its only "
            f"placeholder, got {endpoint!r}"
        ) from exc


def _validate_assistant_text(assistant: dict) -> None:
    """Persona fields are substituted into templates as text: null or a
    non-string would raise on every render, and a blank name renders an
    assistant with no name. A blank role or channel renders its default, and
    an empty avatar is fine (no avatar)."""
    if not isinstance(assistant.get("owner") or {}, dict):
        raise ProfileError("assistant.owner must be a mapping (name, org, context)")
    if not _is_str_list(assistant.get("capabilities") or []):
        raise ProfileError("assistant.capabilities must be a list of text")
    if "name" in assistant and not _non_blank(assistant["name"]):
        raise ProfileError("assistant.name must be non-empty text")
    for key in ("role", "channel", "persona_markdown"):
        if not isinstance(assistant.get(key) or "", str):
            raise ProfileError(f"assistant.{key} must be text")
    identity = assistant.get("identity") or {}
    for key, value in identity.items():
        if not isinstance(value, str):
            raise ProfileError(f"assistant.identity.{key} must be text")
    if "name" in identity and not identity["name"].strip():
        raise ProfileError("assistant.identity.name must be non-empty text")


def _non_blank(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


# Mirrors crm.query.coerce_params: any other type would bind the raw value.
KNOWN_QUERY_PARAM_TYPES = {"duration", "enum", "string"}
CRM_SCHEDULE_KINDS = {"pipeline", "crm_digest"}
_LIKE_RE = re.compile(r"\bLIKE\s+:(?:\w+_)?like\b(\s+ESCAPE\b)?", re.IGNORECASE)


def _validate_query_template(t: Any) -> None:
    if not isinstance(t, dict) or not _non_blank(t.get("name")):
        raise ProfileError("crm.query_templates entries need a name")
    name = t["name"]
    params = t.get("params") or {}
    if not isinstance(params, dict):
        raise ProfileError(f"crm template '{name}' params must be a mapping")
    for pname, spec in params.items():
        spec = spec or {}
        ptype = spec.get("type")
        if ptype not in KNOWN_QUERY_PARAM_TYPES:
            raise ProfileError(
                f"crm template '{name}' param '{pname}' has unknown type "
                f"{ptype!r} (known: {sorted(KNOWN_QUERY_PARAM_TYPES)})"
            )
        if ptype == "enum":
            values = spec.get("values")
            if not isinstance(values, list) or not values:
                raise ProfileError(
                    f"crm template '{name}' enum '{pname}' needs a values list"
                )
            mapping = spec.get("map")
            if mapping is not None and (
                not isinstance(mapping, dict) or set(values) - set(mapping)
            ):
                raise ProfileError(
                    f"crm template '{name}' enum '{pname}' map must cover every "
                    f"value {values}"
                )
    if any((s or {}).get("type") == "string" for s in params.values()):
        likes = _LIKE_RE.findall(t.get("sql") or "")
        if any(not escape for escape in likes):
            # coerce_params escapes % and _ with a backslash; without the
            # ESCAPE clause SQLite would treat them as wildcards again.
            raise ProfileError(
                f"crm template '{name}': every 'LIKE :like' or 'LIKE "
                ":<name>_like' needs ESCAPE '\\'"
            )


def _validate_template_runs(t: dict, *, sql: bool) -> None:
    """Fill the template's parameters as a query would, then compile its SQL
    (the REST adapter runs none)."""
    samples = {
        # A parameter without a default is fine: the caller must name it. A
        # blank text default says the same.
        name: {"duration": "1d", "string": "x"}.get(spec["type"]) or spec["values"][0]
        for name, spec in (t.get("params") or {}).items()
        if spec.get("default") is None
        or (spec["type"] == "string" and spec["default"] == "")
    }
    try:
        binds = coerce_params(t, samples)
        warning = check_template_sql(t.get("sql") or "", binds) if sql else ""
    except ValueError as exc:
        raise ProfileError(f"crm template '{t['name']}': {exc}") from exc
    if warning:
        logger.warning("profile: crm template '%s': %s", t["name"], warning)


def _validate_timezone(tz: Any) -> None:
    if tz in (None, ""):
        return
    if not valid_timezone(str(tz)):
        raise ProfileError(f"assistant.timezone '{tz}' is not a known zone")


def _validate_ops(block: Any) -> None:
    """``assistant.ops``: the ops agent's id (its OpenClaw workspace is
    ``workspace-<agent>``) and an optional display name."""
    if block is None:
        return
    _mapping(block, "assistant.ops", OPS_FIELDS)
    agent = block.get("agent")
    if not isinstance(agent, str) or not _AGENT_ID_RE.fullmatch(agent):
        raise ProfileError(
            "assistant.ops.agent must be an OpenClaw agent id "
            "(lowercase letters, digits, '-' or '_')"
        )


def _validate_search_hygiene(block: Any) -> None:
    if block is None:
        return
    if not isinstance(block, dict):
        raise ProfileError("assistant.search_hygiene must be a mapping")
    for key in ("strip_headings", "blocked_citations"):
        if not _is_str_list(block.get(key) or []):
            raise ProfileError(f"assistant.search_hygiene.{key} must be a list")
    for pattern in block.get("blocked_citations") or []:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ProfileError(
                f"assistant.search_hygiene.blocked_citations: bad regex {pattern!r}"
            ) from exc


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _validate_income_review(block: Any) -> None:
    if block is None:
        return
    if not isinstance(block, dict) or not isinstance(block.get("checklist", ""), str):
        raise ProfileError("income_review must be a mapping with text `checklist`")


def _validate_ledger(block: Any) -> None:
    """`ledger: {books, currency, max_amount}`; checked at load so a typo
    fails here, not on the first /ledger command."""
    if block is None:
        return
    _mapping(block, "ledger", {"books", "currency", "max_amount"})
    books = block.get("books")
    if not _is_str_list(books) or not books or not set(books) <= KNOWN_LEDGER_BOOKS:
        raise ProfileError(
            f"ledger.books must be a non-empty list from {sorted(KNOWN_LEDGER_BOOKS)}"
        )
    currency = block.get("currency", "USD")
    if not (isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency)):
        raise ProfileError("ledger.currency must be a 3-letter code like USD")
    _positive(block.get("max_amount", 100000), "ledger.max_amount")


def _validate_paper(block: Any) -> None:
    """`paper:` sleeves (TR-023); rules live in paper.models so the loader
    and the generator can never disagree about what is valid."""
    from paper.models import PaperError, parse_config

    try:
        parse_config(block)
    except PaperError as exc:
        raise ProfileError(f"paper: {exc}") from exc


def _validate_outreach(block: Any) -> None:
    if block is None:
        return
    if not isinstance(block, dict):
        raise ProfileError("outreach must be a mapping")
    venues = block.get("venue_actions") or {}
    if not isinstance(venues, dict) or not all(
        isinstance(v, str) and v.strip() for v in venues.values()
    ):
        raise ProfileError("outreach.venue_actions must map channel -> action text")
    unknown = set(venues) - KNOWN_OUTREACH_CHANNELS
    if unknown:
        raise ProfileError(
            f"outreach.venue_actions channels {sorted(map(str, unknown))} are unknown "
            f"(known: {sorted(KNOWN_OUTREACH_CHANNELS)})"
        )
    if not _is_str_list(block.get("banned_actions") or []):
        raise ProfileError("outreach.banned_actions must be a list of phrases")
    for key in ("audience", "web_venues"):
        if block.get(key) is not None and not isinstance(block[key], str):
            raise ProfileError(f"outreach.{key} must be text")


def _validate_deal_policy(block: dict) -> None:
    share = block.get("too_good_share")
    if share is not None and (
        isinstance(share, bool)
        or not isinstance(share, int | float)
        or not 0 < share < 1
    ):
        raise ProfileError(
            f"homelab_deals.too_good_share must be between 0 and 1, got {share!r}"
        )
    cap = block.get("max_per_target")
    if cap is not None:
        _positive(cap, "homelab_deals.max_per_target")
    flags = block.get("red_flags") or {}
    if not isinstance(flags, dict) or not all(_is_str_list(v) for v in flags.values()):
        raise ProfileError("homelab_deals.red_flags must map a label -> [phrases]")
    if block.get("exclude") is not None and not _is_str_list(block["exclude"]):
        raise ProfileError("homelab_deals.exclude must be a list of phrases")
    for key in ("part_categories", "memory_check_categories"):
        if block.get(key) is not None and not _is_str_list(block[key]):
            raise ProfileError(f"homelab_deals.{key} must be a list of categories")
    advisor = block.get("advisor") or {}
    if not isinstance(advisor, dict) or not _is_str_list(advisor.get("rules") or []):
        raise ProfileError("homelab_deals.advisor needs audience text and a rules list")
    ebay = (block.get("sources") or {}).get("ebay") or {}
    cats = ebay.get("categories") or {}
    if not isinstance(cats, dict) or not all(str(v).isdigit() for v in cats.values()):
        raise ProfileError(
            "homelab_deals.sources.ebay.categories must map a target category "
            "to a numeric eBay category id"
        )


HOMELAB_TOP_KEYS = {"home_assistant", "kuma", "census", "source_down_after"}
HOMELAB_HA_KEYS = {
    "url",
    "token",
    "battery_low",
    "unavailable_after_minutes",
    "flood_threshold",
    "ignore_entities",
    "actions",
    "local_file",
}
HOMELAB_HA_NUMBERS = ("battery_low", "unavailable_after_minutes", "flood_threshold")
HOMELAB_CENSUS_NUMBERS = ("max_age_hours",)
HOMELAB_KUMA_KEYS = {"url", "slug", "ca_cert"}
HOMELAB_CENSUS_KEYS = {"url", "max_age_hours"}


def _homelab_section(block: dict, key: str, allowed: set[str]) -> dict:
    section = block.get(key)
    return {} if section is None else _mapping(section, f"homelab.{key}", allowed)


def _homelab_positive(where: str, section: dict, keys: tuple[str, ...]) -> None:
    for key in keys:
        if section.get(key) is not None:
            _positive(section[key], f"homelab.{where}{key}")


def _validate_homelab(block: Any) -> None:
    """Shape of the ``homelab`` block; unknown keys fail at every level.

    ``${VAR}`` values resolve to "" before validation, and an empty url or
    token means "source not configured", so only the shape is checked.
    """
    if block is None:
        return
    _mapping(block, "homelab", HOMELAB_TOP_KEYS)
    _homelab_positive("", block, ("source_down_after",))
    ha = _homelab_section(block, "home_assistant", HOMELAB_HA_KEYS)
    kuma = _homelab_section(block, "kuma", HOMELAB_KUMA_KEYS)
    census = _homelab_section(block, "census", HOMELAB_CENSUS_KEYS)
    _homelab_positive("home_assistant.", ha, HOMELAB_HA_NUMBERS)
    _homelab_positive("census.", census, HOMELAB_CENSUS_NUMBERS)
    numbers = {*HOMELAB_HA_NUMBERS, *HOMELAB_CENSUS_NUMBERS}
    for where, section in (("home_assistant", ha), ("kuma", kuma), ("census", census)):
        for key, value in section.items():
            if key in ("ignore_entities", "actions"):
                continue
            if key in numbers and isinstance(value, int):
                continue
            if not isinstance(value, str):
                raise ProfileError(f"homelab.{where}.{key} must be text")
    if ha.get("ignore_entities") is not None and not _is_str_list(
        ha["ignore_entities"]
    ):
        raise ProfileError("homelab.home_assistant.ignore_entities must be a list")
    from homelab.actions import parse_rules

    try:
        parse_rules(ha.get("actions"))
    except ValueError as exc:
        raise ProfileError(f"homelab.home_assistant.actions: {exc}") from exc


def _validate_homelab_deals(block: dict | None) -> None:
    if block is None:
        return
    _validate_deal_policy(block)
    for source in block.get("sources") or {}:
        if source not in KNOWN_DEAL_SOURCE_KINDS:
            raise ProfileError(
                f"homelab_deals source '{source}' is unknown "
                f"(known: {sorted(KNOWN_DEAL_SOURCE_KINDS)})"
            )
    gaps = block.get("stack_gaps") or {}
    names: set[str] = set()
    for t in block.get("targets") or []:
        name = t.get("name")
        if not name or not t.get("query"):
            raise ProfileError(f"homelab_deals target {t!r} needs name and query")
        price = t.get("max_price_great")
        _positive(price, f"homelab_deals target '{name}' max_price_great", int | float)
        parts = t.get("parts_cost")
        if parts is not None:
            _positive(parts, f"homelab_deals target '{name}' parts_cost", int | float)
        need = t.get("need", "want")
        if need not in ("need", "want", "watch"):
            raise ProfileError(
                f"homelab_deals target '{name}' need must be need, want or "
                f"watch, got {need!r}"
            )
        unknown = [g for g in t.get("fills") or [] if g not in gaps]
        if unknown:
            raise ProfileError(
                f"homelab_deals target '{name}' fills {unknown} not declared "
                f"in stack_gaps (known: {sorted(gaps)})"
            )
        if t.get("exclude") is not None and not _is_str_list(t["exclude"]):
            raise ProfileError(
                f"homelab_deals target '{name}' exclude must be a list of phrases"
            )
        if name in names:
            raise ProfileError(f"homelab_deals target '{name}' is duplicated")
        names.add(name)
    # Build the targets the scanner would build, so anything load_targets
    # rejects fails here at load time instead of at 08:30.
    try:
        load_targets(block)
    except (ValueError, TypeError, KeyError) as exc:
        raise ProfileError(f"homelab_deals: {exc}") from exc


_ACTIVE: dict[str, Any] = {}


def active_profile() -> Profile | None:
    """The running tenant's profile, reloaded when its file changes.

    Hot paths (every heartbeat prompt, every report) read tenant config
    through this instead of re-parsing YAML. None when no profile loads.
    """
    name = os.environ.get("CLAWRANGE_PROFILE") or "starter"
    path = default_profiles_dir() / name / "profile.yaml"
    try:
        stamp = (name, path.stat().st_mtime_ns)
    except OSError:
        return None
    if _ACTIVE.get("stamp") != stamp:
        try:
            _ACTIVE.update(stamp=stamp, profile=load_profile(name))
        except Exception as exc:
            logger.warning("active_profile: %s failed to load: %s", name, exc)
            _ACTIVE.update(stamp=stamp, profile=None)
    return _ACTIVE.get("profile")


def operator_name(profile: Profile | None = None) -> str:
    """How prompts and labels refer to the operator: `assistant.owner.name`,
    else "the operator". Keeps any one person's name out of core code."""
    profile = profile or active_profile()
    owner = (profile.assistant.get("owner") or {}) if profile else {}
    return str(owner.get("name") or "").strip() or "the operator"


def search_hygiene(profile: Profile | None = None) -> dict:
    """The persona's `assistant.search_hygiene` block: `strip_headings`
    (persona sections kept out of web-search prompts) and
    `blocked_citations` (regexes for citation URLs/titles to drop)."""
    profile = profile or active_profile()
    return (profile.assistant.get("search_hygiene") or {}) if profile else {}


def resolve_subreddits(brain_db, subreddits, project_slug) -> list[str]:
    """Subreddits for a scan: explicit ones, else the project's, else the
    profile default. Shared by the /scan API route and the chat command."""
    if subreddits:
        return list(subreddits)
    if project_slug:
        from brain_db import project_list

        project = brain_db.get_project(project_slug)
        if project:
            subs = project_list(project, "subreddits")
            if subs:
                return subs
    return default_subreddits()


def default_subreddits(profile: Profile | None = None) -> list[str]:
    """Subreddits for scans that name none: `reddit.default_subreddits`,
    else the union of the tracked projects' subreddits."""
    profile = profile or active_profile()
    if profile is None:
        return []
    configured = (profile.raw.get("reddit") or {}).get("default_subreddits")
    if configured:
        return [str(s) for s in configured]
    subs: dict[str, None] = {}
    for proj in profile.projects:
        for sub in proj.get("subreddits") or []:
            subs.setdefault(str(sub), None)
    return list(subs)


def hour_in_window(
    now_utc: datetime, start_hour: int, end_hour: int, tz_name: str
) -> bool:
    """Return True when `now_utc` falls inside the half-open
    [start_hour, end_hour) window in the named tz.

    DST-aware via zoneinfo: the named zone's offset is resolved for the
    given date, so a quiet-hours window stays anchored to local clock
    time across the daylight-saving boundary.

    End hour is exclusive: a window of (0, 5) covers 00:00:00 through
    04:59:59 local, so the */5 cron fire at exactly 05:00 wakes the
    pulse back up. Wrap-around windows (e.g. 22 → 6) are supported.
    """
    local = now_utc.astimezone(ZoneInfo(tz_name))
    hour = local.hour
    if start_hour == end_hour:
        return False
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def valid_timezone(name: str) -> bool:
    """True when zoneinfo knows `name`."""
    try:
        ZoneInfo(name)
    except (ValueError, KeyError):  # ZoneInfoNotFoundError is a KeyError
        return False
    return True


def operator_timezone(
    profile: Profile | None = None,
    *,
    override_env: str | None = None,
    fallback: str | None = None,
) -> str:
    """The operator's timezone: SCHEDULER_TZ, else the profile's
    `assistant.timezone`, else UTC. One source for schedules, quiet hours,
    the heartbeat watchdog and report headers.

    `override_env` names a narrower env override checked first (the
    watchdog's HEARTBEAT_WATCH_TZ); an unknown zone there is skipped.
    `fallback` replaces an unknown operator zone. Without it the configured
    value comes back as is, so a caller can report it (the scheduler does).
    """
    if override_env:
        override = os.getenv(override_env, "").strip()
        if override and valid_timezone(override):
            return override
    tz = os.getenv("SCHEDULER_TZ", "").strip()
    if not tz:
        profile = profile or active_profile()
        # a bad profile must not break a clock
        tz = (
            "UTC"
            if profile is None
            else str(profile.assistant.get("timezone") or "UTC")
        )
    if fallback is not None and not valid_timezone(tz):
        return fallback
    return tz


# Generators that act on one profile's data take it as kwargs.profile_name.
_PROFILE_SCOPED_KINDS = {"persona_reflect"}


def _default_profile_name(raw: dict, name: str) -> None:
    """Fill ``profile_name`` for profile-scoped schedules from the directory,
    so a ``cp -r`` copy of a profile works under its own name."""
    for s in (raw.get("seeds") or {}).get("schedules") or []:
        if isinstance(s, dict) and s.get("kind") in _PROFILE_SCOPED_KINDS:
            kwargs = s.get("kwargs") or {}
            if isinstance(kwargs, dict):
                kwargs.setdefault("profile_name", name)
                s["kwargs"] = kwargs


def load_profile(
    name: str | None = None,
    *,
    env: dict[str, str] | None = None,
    profiles_dir: Path | str | None = None,
    known_generator_kinds: set[str] | None = None,
    validate_profile: bool = True,
) -> Profile:
    """Load, env-resolve, and validate a tenant profile.

    ``name`` defaults to ``CLAWRANGE_PROFILE`` then ``"starter"`` — the
    identity-free profile shipped for fresh clones.
    """
    if env is None:
        env = dict(os.environ)
    name = name or env.get("CLAWRANGE_PROFILE") or "starter"
    if not _PROFILE_NAME_RE.fullmatch(name):
        raise ProfileError(f"invalid profile name {name!r}: use [a-z0-9_-]+")

    base = Path(profiles_dir) if profiles_dir is not None else default_profiles_dir()
    path = base / name / "profile.yaml"
    if not path.exists():
        raise ProfileError(f"profile not found: {path}")

    raw = yaml.safe_load(path.read_text()) or {}
    if not isinstance(raw, dict):
        raise ProfileError(f"profile {name} is not a YAML mapping")
    raw = resolve_env(raw, env)
    _default_profile_name(raw, name)

    profile = Profile(name=name, raw=raw)
    if validate_profile:
        validate(profile, known_generator_kinds=known_generator_kinds)
    return profile
