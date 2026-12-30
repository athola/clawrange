"""Chat commands answered inside the proxy.

Covers /tier, !help, !task, !persona (alias !learn), /sched, /scan,
/projects, !home, !net and /ledger. Each returns a synthetic response and
never reaches a provider. Shared helpers and state are read from `llm` at
call time. Never import `llm_proxy` here: it sits on top of this module.

The dispatchers llm_proxy calls (`_dispatch_task_command`,
`_dispatch_marketing_command`, `_dispatch_persona_command`,
`_dispatch_home_command`, `_dispatch_ledger_command`) return a synthetic
response, which llm_proxy wraps as SSE for a streaming client. It calls the
/tier and !help handlers directly. The handlers below the dispatchers return
plain text, except the persona one.
"""

import asyncio
import hashlib
import logging
import re
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse

import github_search
import heartbeat
import llm
import persona_api
import persona_learning
import reddit_search
import research_router
import telegram
import tenant_profile
from brain_db import NameTaken, TaskStatus, project_list
from commands import REGISTRY, leading_command
from errors import UpstreamError
from homelab import HOMELAB_NOT_CONFIGURED, HOMELAB_REPLY_MARKER
from homelab import report as homelab_report
from homelab import service as homelab_service
from homelab.config import HomelabConfig
from ledger import LEDGER_REPLY_MARKER
from ledger import service as ledger_service
from tasks_api import TaskCreate

logger = logging.getLogger("clawrange.chat_commands")


def _reply(text: str) -> JSONResponse:
    """The one place a chat command's text becomes a response."""
    return llm._synthetic_response(text)


async def _handle_tier_command() -> JSONResponse:
    """Return current tier status, balance, and circuit breaker state."""
    lines = ["Tier Status\n"]
    for t in llm.tier_snapshot():
        lines.append(f"  [{t['status']}] {t['name']} — {t['description']}")

    # Refresh the cache (rate-limited inside), then display what is known.
    await llm._check_openrouter_balance()
    lines.append("")
    lines.append(
        f"OpenRouter balance: {llm.describe_balance()} "
        f"(floor: ${llm.OPENROUTER_BALANCE_FLOOR:.2f})"
    )

    if llm._last_tier_used:
        lines.append(f"Last used: {llm._last_tier_used}")
    else:
        lines.append("Last used: none yet")

    lines.append("Paid tier: only when you add !paid at the end of a message")
    return _reply("\n".join(lines))


# ─── !help Command ─────────────────────────────────────────────


_COMMAND_REFERENCE = """ClawRange Command Reference
(From Telegram use the / forms: OpenClaw treats any message starting
with ! as a shell command. Its own /help, /status and /learn take
precedence, so type "help" for this list.)

TASK MANAGEMENT
  /task <description>      Create a new task (priority 3)
  /tasks                   Show current task queue
  /task list               Same as /tasks
  /task tail               Show recently finished tasks (newest first)
  /task cancel <id>        Cancel a pending/active task
  /task priority <id> <1-5> Change priority (1=urgent, 5=low)

HOMELAB (needs a profile with a homelab block)
  /home                    Home Assistant and Uptime Kuma summary
  /home <text>             Search entities by name or id (max 15)
  /net                     Census, ports, router version, KEV, Kuma monitors
  /home do <domain.service> <entity_id>
                           Ask to run an allowlisted action; the code
                           arrives as a separate Telegram message
  /home confirm <code>     Run it (code lasts 2 minutes, one use)

LEDGER (needs a profile with a ledger block; each its own message)
  /ledger add <amount> income|expense <alias> [--cat C] [--date D] [note]
  /ledger hours <h> <alias>   Log hours against a client alias
  /ledger undo <id>        Record a reversal (entries are never edited)
  /ledger list [n] | month [YYYY-MM] | verify

PERSONA
  /persona <feedback>      Queue a persona enhancement as a [DRAFT] proposal
  /persona reflect         Ask the LLM for one persona suggestion

SYSTEM STATUS
  /tier                    Show LLM tier status and balance ("status" works too)
  help                     This command reference

HTTP API (workflows port 5678; every route below needs
  Authorization: Bearer $PROXY_AUTH_TOKEN, which chat does not have)

  Brain slugs use hierarchy: client/acme-corp, incident/wifi-site2, person/bob-smith
  Page types: client, system, incident, decision, note, person, company, project

BRAIN API
  POST /brain/pages              Create or update a page
  GET  /brain/pages/{slug}       Get page with timeline + tags
  DELETE /brain/pages/{slug}     Delete a page
  GET  /brain/pages              List pages (filter: ?page_type=client)
  GET  /brain/search?q=...       Hybrid search (modes: keyword, vector, hybrid)
  POST /brain/pages/{slug}/timeline    Append timeline entry
  GET  /brain/pages/{slug}/timeline    List timeline entries
  POST /brain/pages/{slug}/links       Add link to another page
  GET  /brain/pages/{slug}/links       List links
  GET  /brain/pages/{slug}/graph       Traverse knowledge graph (?depth=2)
  POST /brain/pages/{slug}/tags        Set tags
  GET  /brain/pages/{slug}/versions    Version history
  GET  /brain/pages/{slug}/chunks      Content chunks

TASK API
  POST /task                     Create task
  GET  /task                     List tasks (?status=pending)
  GET  /task/{id}                Get task by ID
  POST /task/{id}/claim          Mark task active
  POST /task/{id}/result         Complete task with result
  DELETE /task/{id}              Cancel task

HEALTH
  GET  /healthz                  Service health + brain status (no token)
  GET  /tier                     Tier status JSON (no token)

MARKETING
  /projects list                 List tracked GitHub projects
  /projects show <slug>          Show project details
  /projects add <slug> <owner>/<repo> [--topics ...] [--subs ...]
  /projects rm <slug>

  /sched list [--paused]         List scheduled jobs (--paused: paused only)
  /sched add <name> cron "<expr>" -- <generator>
  /sched pause|resume|rm|run <id|name>

  /scan reddit <topic> [--subs ...] [--project <slug>]
  /scan github <topic> [--kind repos|issues] [--stars 5]
  /scan github traffic [slug]    Pull repo traffic stats
  /scan web <prompt>             LLM web search

  /marketing                     Queue Reddit + GitHub scan tasks for every
                                 tracked project (runs morning_scan)"""


def _handle_help() -> JSONResponse:
    """Return full command reference — all intercepted commands and brain operations."""
    return _reply(_COMMAND_REFERENCE + "\n\n" + REGISTRY.help_text())


# ─── !task Command ──────────────────────────────────────────────


_TASK_ACTIONS = ("cancel", "priority", "list", "tail")

_DONE_MARKERS = {"completed": "✅", "failed": "❌", "blocked": "❓"}


def _first_token(text: str) -> tuple[str, str]:
    """Split off the first whitespace-delimited word: (word lowercased, rest).

    Commands match on the whole first word, so "tailor" is not "tail" and
    "/schedule" is not "/sched"."""
    parts = text.split(None, 1)
    if not parts:
        return "", ""
    return parts[0].lower(), parts[1].strip() if len(parts) > 1 else ""


_LIST_FLAGS = ("--subs", "--topics")


def _csv(value: str | None) -> list[str]:
    """The items of a comma-separated list, without blanks."""
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _parse_flags(
    parts: list[str], flags: tuple[str, ...]
) -> tuple[list[str], dict[str, str]]:
    """Pull `--flag value` pairs out of a token list.

    Returns the remaining positional tokens and {flag: value}. A flag with
    no value after it is kept as a positional token. A list flag's value goes
    on over spaces beside its commas: "--subs a, b" is one list."""
    positional: list[str] = []
    values: dict[str, str] = {}
    i = 0
    while i < len(parts):
        if parts[i] in flags and i + 1 < len(parts):
            flag, value = parts[i], parts[i + 1]
            i += 2
            while (
                flag in _LIST_FLAGS
                and i < len(parts)
                and parts[i] not in flags
                and (value.endswith(",") or parts[i].startswith(","))
            ):
                value += parts[i]
                i += 1
            values[flag] = value
        else:
            positional.append(parts[i])
            i += 1
    return positional, values


def _ops_name() -> str:
    """Who works the queue: the profile's `assistant.ops.name`, else a
    neutral label (no operator's agent name in core code)."""
    profile = tenant_profile.active_profile()
    ops = ((getattr(profile, "assistant", None) or {}).get("ops")) or {}
    return str(ops.get("name") or "").strip() or "The ops agent"


# ─── Marketing Commands (/sched, /scan, /projects) ──────────────

_MARKETING_PREFIXES = (
    "/sched",
    "!sched",
    "/scan",
    "!scan",
    "/projects",
    "!projects",
    "/marketing",
    "!marketing",
)


def _extract_marketing_command(msg: str) -> dict | None:
    """Parse marketing commands. Returns dict with verb, subcmd, args or None."""
    prefix, rest = _first_token(msg.strip())
    if prefix not in _MARKETING_PREFIXES:
        return None
    verb = prefix.lstrip("/!")
    if verb == "marketing":
        return {"verb": "sched", "subcmd": "run", "args": "morning_scan"}
    if not rest:
        return {"verb": verb, "subcmd": "list", "args": ""}
    subcmd, args = _first_token(rest)
    return {"verb": verb, "subcmd": subcmd, "args": args}


async def _dispatch_marketing_command(
    cmd: dict, *, brain_db, scheduler=None
) -> JSONResponse:
    """Route parsed marketing commands to handlers.

    ``scheduler`` is the live APScheduler (None outside the app lifespan)."""
    verb = cmd["verb"]
    subcmd = cmd["subcmd"]
    args = cmd["args"]

    try:
        if verb == "sched":
            text = await _handle_sched_command(
                subcmd, args, brain_db=brain_db, scheduler=scheduler
            )
        elif verb == "scan":
            text = await _handle_scan_command(subcmd, args, brain_db=brain_db)
        elif verb == "projects":
            text = await _handle_projects_command(subcmd, args, brain_db=brain_db)
        else:
            text = f"Unknown command: {verb}"
    except Exception as exc:
        logger.exception("chat command /%s %s failed", verb, subcmd)
        text = f"Error: {exc}"

    return _reply(text)


def _sched_list(args: str, *, brain_db) -> str:
    scheds = brain_db.list_schedules()
    if not scheds:
        return (
            "No schedules configured. Use /sched add <name> cron "
            '"<expr>" -- <generator>'
        )
    if "--paused" in args.split():
        scheds = [s for s in scheds if s.get("paused")]
        if not scheds:
            return "No paused schedules."
    lines = ["Scheduled Jobs:\n"]
    for s in scheds:
        status = "PAUSED" if s.get("paused") else "ACTIVE"
        last = s.get("last_status", "never")
        lines.append(
            f"  [{status}] {s['name']} ({s['id']})\n"
            f"    cron: {s['cron']} | kind: {s['kind']}\n"
            f"    last: {last or 'never'}"
        )
    lines.append("\n/sched show|pause|resume|rm|run <id|name>")
    return "\n".join(lines)


def _sched_show(args: str, *, brain_db) -> str:
    sched = brain_db.get_schedule(args.strip())
    if not sched:
        return f"Schedule not found: {args}"
    return (
        f"Schedule: {sched['name']} ({sched['id']})\n"
        f"  Kind: {sched['kind']}\n"
        f"  Cron: {sched['cron']}\n"
        f"  Kwargs: {sched.get('kwargs', '{}')}\n"
        f"  Paused: {bool(sched.get('paused'))}\n"
        f"  Last run: {sched.get('last_run', 'never')}\n"
        f"  Last status: {sched.get('last_status', 'never')}"
    )


async def _sched_add(args: str, *, brain_db, scheduler) -> str:
    import shlex

    try:
        parts = shlex.split(args, posix=True)
    except ValueError:
        return 'Parse error. Usage: /sched add <name> cron "<expr>" -- <generator>'

    if "--" in parts:
        split_idx = parts.index("--")
        before_dash = parts[:split_idx]
        after_dash = parts[1 + split_idx :]
    else:
        before_dash = parts
        after_dash = []

    if len(before_dash) < 3:
        return 'Usage: /sched add <name> cron "<expr>" -- <generator>'

    name = before_dash[0]
    cron_expr = " ".join(before_dash[2:])
    kind = after_dash[0] if after_dash else "custom_scan"
    kwargs = {"topic": " ".join(after_dash[1:])} if after_dash[1:] else {}

    from scheduler import add_schedule, validate_schedule

    try:
        validate_schedule(kind, cron_expr, kwargs)
    except ValueError as exc:
        return f"Schedule not added: {exc}"

    sched_id = hashlib.md5(name.encode()).hexdigest()[:8]

    # The id comes from the name, so adding a name again replaces it.
    done = "replaced" if brain_db.get_schedule(sched_id) else "added"
    try:
        await add_schedule(scheduler, brain_db, sched_id, name, kind, cron_expr, kwargs)
    except NameTaken as exc:
        return f"Schedule not added: {exc}"
    return f"Schedule {done}: {name} ({sched_id})\n  cron: {cron_expr}\n  kind: {kind}"


async def _sched_change(subcmd: str, args: str, *, brain_db, scheduler) -> str:
    """/sched pause, resume and rm."""
    from scheduler import pause_schedule, remove_schedule, resume_schedule

    # Resolve <id|name> first: the scheduler helpers and job ids are
    # keyed by id only.
    sched = brain_db.get_schedule(args.strip())
    if not sched:
        return f"Schedule not found: {args}"
    label = f"{sched['name']} ({sched['id']})"
    if subcmd == "pause":
        await pause_schedule(scheduler, brain_db, sched["id"])
        return f"Paused: {label}"
    if subcmd == "resume":
        await resume_schedule(scheduler, brain_db, sched["id"])
        return f"Resumed: {label}"
    await remove_schedule(scheduler, brain_db, sched["id"])
    return f"Removed: {label}"


async def _sched_run(args: str, *, brain_db) -> str:
    from generators import GENERATORS
    from scheduler import run_generator, run_schedule_now

    target = args.strip()
    if not brain_db.get_schedule(target) and target in GENERATORS:
        # /marketing names the morning_scan generator, which no shipped
        # profile seeds as a schedule: run the generator itself once.
        await run_generator(target, brain_db=brain_db)
        return f"Ran generator {target} once (no schedule by that name)."
    try:
        result = await run_schedule_now(brain_db, target)
    except ValueError as e:
        return str(e)
    status = result.get("status", "unknown")
    if result.get("error"):
        status = f"{status}: {result['error']}"
    return f"Ran schedule: {result.get('schedule_id', args)} — {status}"


async def _handle_sched_command(
    subcmd: str, args: str, *, brain_db, scheduler=None
) -> str:
    """Handle /sched subcommands.

    Changes go through the scheduler helpers with the live APScheduler, as
    the HTTP routes do, so a pause/resume/add/rm takes effect immediately
    instead of at the next restart."""
    if subcmd == "list":
        return _sched_list(args, brain_db=brain_db)
    if subcmd in ("show", "info"):
        return _sched_show(args, brain_db=brain_db)
    if subcmd == "add":
        return await _sched_add(args, brain_db=brain_db, scheduler=scheduler)
    if subcmd in ("pause", "resume", "rm", "remove", "delete"):
        return await _sched_change(subcmd, args, brain_db=brain_db, scheduler=scheduler)
    if subcmd == "run":
        return await _sched_run(args, brain_db=brain_db)
    return (
        "Usage:\n"
        "  /sched list [--paused]\n"
        "  /sched show <id|name>\n"
        '  /sched add <name> cron "<expr>" -- <generator>\n'
        "  /sched pause <id|name>\n"
        "  /sched resume <id|name>\n"
        "  /sched rm <id|name>\n"
        "  /sched run <id|name>"
    )


async def _scan_reddit(args: str, *, brain_db) -> str:
    # /scan reddit <topic> [--subs ...] [--project <slug>] [--since 7d]
    topic, subreddits, project_slug, since = _parse_scan_args(args)
    if not topic:
        return "Usage: /scan reddit <topic> [--subs sub1,sub2] [--project <slug>]"

    subreddits = tenant_profile.resolve_subreddits(brain_db, subreddits, project_slug)

    if reddit_search.retired():
        return reddit_search.RETIRED_REASON
    try:
        results: list = await reddit_search.search_subreddits(
            topic, subreddits, since=since, limit_per_sub=10
        )
    except UpstreamError as exc:
        return f"Reddit search unavailable: {exc}"
    except ValueError as exc:
        return f"Reddit scan not run: {exc}"

    if not results:
        return f"No Reddit results for '{topic}' in {subreddits}"

    lines = [f"Reddit scan: {topic} ({len(results)} results)\n"]
    for i, r in enumerate(results[:10], 1):
        lines.append(
            f"{i}. {r.title}\n"
            f"   r/{r.subreddit} | {r.score}pts | {r.comments} comments\n"
            f"   {r.url}"
        )
        if r.snippet:
            lines.append(f"   {r.snippet[:120]}")

    if len(results) > 10:
        lines.append(f"\n... and {len(results) - 10} more")

    return "\n".join(lines)


async def _scan_github(args: str, *, brain_db) -> str:
    word, rest = _first_token(args)
    if word == "traffic":
        return await _github_traffic(rest.split()[0] if rest else "", brain_db)

    # /scan github <topic> [--kind repos|issues] [--stars 5]
    positional, flags = _parse_flags(args.split(), ("--kind", "--stars"))
    topic = " ".join(positional)
    kind = flags.get("--kind", "repos")
    try:
        min_stars = int(flags.get("--stars", "0"))
    except ValueError:
        min_stars = 0

    if not topic:
        return "Usage: /scan github <topic> [--kind repos|issues] [--stars 5]"

    try:
        if kind == "issues":
            results: list = await github_search.search_issues(topic)
        else:
            results = await github_search.search_repos(topic, min_stars=min_stars)
    except UpstreamError as exc:
        return f"GitHub search unavailable: {exc}"

    if not results:
        return f"No GitHub results for '{topic}'"

    lines = [f"GitHub scan ({kind}): {topic} ({len(results)} results)\n"]
    for i, r in enumerate(results[:10], 1):
        # search_repos returns pydantic models with two possible shapes
        # (repo vs web/code result); narrow at runtime via hasattr and
        # access through Any since the fields aren't statically declared.
        item: Any = r
        if hasattr(item, "full_name"):
            lines.append(
                f"{i}. {item.full_name} ({item.stars}*)\n"
                f"   {item.description or 'No description'}\n"
                f"   {item.url}"
            )
        else:
            lines.append(f"{i}. {item.title}\n   {item.url}")

    return "\n".join(lines)


async def _scan_web(args: str) -> str:
    if not args:
        return "Usage: /scan web <prompt>"
    try:
        result = await llm._llm_call(args, max_tokens=1000, web_search=True)
    except UpstreamError as exc:
        return f"Web search unavailable: {exc}"
    # None means every search tier failed, not "nothing found".
    if not result:
        reason = llm.describe_last_failure() or "no search tier answered."
        return f"Web search unavailable: {reason}"
    return result


async def _handle_scan_command(subcmd: str, args: str, *, brain_db) -> str:
    """Handle /scan subcommands."""
    if subcmd == "reddit":
        return await _scan_reddit(args, brain_db=brain_db)
    if subcmd == "github":
        return await _scan_github(args, brain_db=brain_db)
    if subcmd == "web":
        return await _scan_web(args)
    return (
        "Usage:\n"
        "  /scan reddit <topic> [--subs sub1,sub2] [--project <slug>]\n"
        "  /scan github <topic> [--kind repos|issues] [--stars 5]\n"
        "  /scan github traffic [project-slug]\n"
        "  /scan web <prompt>"
    )


def _traffic_lines(owner: str, repo: str, traffic) -> str:
    return (
        f"Traffic for {owner}/{repo} (14 days)\n"
        f"  Views: {traffic.views_count} ({traffic.views_uniques} unique)\n"
        f"  Clones: {traffic.clones_count} ({traffic.clones_uniques} unique)"
    )


async def _github_traffic(slug: str, brain_db) -> str:
    """/scan github traffic [slug]: one project, or every tracked one."""
    if slug:
        project = brain_db.get_project(slug)
        if not project:
            return f"Project not found: {slug}"
        projects = [project]
    else:
        projects = brain_db.list_projects()
        if not projects:
            return "No projects tracked. Use /projects add first."

    blocks = []
    for proj in projects:
        owner, repo = proj["owner"], proj["repo"]
        traffic = await github_search.get_self_traffic(owner, repo)
        if traffic:
            blocks.append(_traffic_lines(owner, repo, traffic))
        else:
            blocks.append(await research_router.traffic_unavailable(owner, repo))
    return "\n\n".join(blocks)


def _parse_scan_args(args: str) -> tuple[str, list[str], str | None, str]:
    """Parse scan arguments, extracting topic, subreddits, project, since."""
    positional, flags = _parse_flags(args.split(), ("--subs", "--project", "--since"))
    return (
        " ".join(positional),
        _csv(flags.get("--subs")),
        flags.get("--project"),
        flags.get("--since", "7d"),
    )


def _projects_list(brain_db) -> str:
    projects = brain_db.list_projects()
    if not projects:
        return "No projects tracked. Use /projects add <slug> <owner>/<repo>"
    lines = ["Tracked Projects:\n"]
    for p in projects:
        sub_list = project_list(p, "subreddits")
        lines.append(
            f"  {p['slug']} — {p['owner']}/{p['repo']}\n"
            f"    subs: {', '.join(sub_list[:5]) or 'none'}\n"
            f"    posture: {p.get('posture', 'none') or 'none'}"
        )
    return "\n".join(lines)


def _projects_show(args: str, brain_db) -> str:
    slug = args.strip()
    project = brain_db.get_project(slug)
    if not project:
        return f"Project not found: {slug}"

    return (
        f"Project: {project['slug']}\n"
        f"  Repo: {project['owner']}/{project['repo']}\n"
        f"  Topics: {project_list(project, 'topics')}\n"
        f"  Subreddits: {project_list(project, 'subreddits')}\n"
        f"  Search terms: {project_list(project, 'search_terms')}\n"
        f"  Posture: {project.get('posture', 'none')}"
    )


def _projects_add(args: str, brain_db) -> str:
    import shlex

    try:
        parts = shlex.split(args, posix=True)
    except ValueError:
        return (
            "Parse error. Usage: /projects add <slug> <owner>/<repo> "
            "[--topics ...] [--subs ...]"
        )

    # A word left over is a misspelled flag or a value that needs quotes.
    left, flags = _parse_flags(parts[2:], ("--topics", "--subs", "--posture"))
    if len(parts) < 2 or left:
        return (
            "Usage: /projects add <slug> <owner>/<repo> "
            '[--topics a,b] [--subs a,b] [--posture "..."]'
        )

    slug = parts[0]
    owner_repo = parts[1]
    if "/" not in owner_repo:
        return "Format: owner/repo"
    owner, repo = owner_repo.split("/", 1)

    # On a project already tracked, a setting not typed here is kept.
    current = brain_db.get_project(slug) or {}

    def listed(flag: str, key: str) -> list[str]:
        if flag not in flags:
            return project_list(current, key)
        return _csv(flags[flag])

    try:
        brain_db.upsert_project(
            slug,
            owner,
            repo,
            listed("--topics", "topics"),
            listed("--subs", "subreddits"),
            project_list(current, "search_terms"),
            flags.get("--posture", current.get("posture") or ""),
        )
    except (NameTaken, ValueError) as exc:
        return f"Project not added: {exc}"
    return f"Project added: {slug} ({owner}/{repo})"


async def _handle_projects_command(subcmd: str, args: str, *, brain_db) -> str:
    """Handle /projects subcommands."""
    if subcmd in ("list", ""):
        return _projects_list(brain_db)
    if subcmd == "show":
        return _projects_show(args, brain_db)
    if subcmd == "add":
        return _projects_add(args, brain_db)
    if subcmd in ("rm", "remove"):
        slug = args.strip()
        if brain_db.delete_project(slug):
            return f"Removed project: {slug}"
        return f"Project not found: {slug}"

    return (
        "Usage:\n"
        "  /projects list\n"
        "  /projects show <slug>\n"
        "  /projects add <slug> <owner>/<repo> "
        '[--topics ...] [--subs ...] [--posture "..."]\n'
        "  /projects rm <slug>"
    )


def _extract_task_command(msg: str) -> dict | None:
    """Parse task commands. Returns dict with 'type' and relevant fields, or None."""
    stripped = msg.strip()
    lower = stripped.lower()

    # !tasks or /tasks → list
    if lower in ("!tasks", "/tasks", "!task", "/task", "!task list", "/task list"):
        return {"type": "list"}

    # !task <action> <args>
    for prefix in ("!task ", "/task "):
        if lower.startswith(prefix):
            rest = stripped[len(prefix) :].strip()
            # Whole first word only: "tailor the resume" is a new task.
            action, args = _first_token(rest)
            if action in ("list", "tail"):
                return {"type": action}
            if action in _TASK_ACTIONS:
                return {"type": "action", "action": action, "args": args}
            # Default: create a new task
            if rest:
                return {"type": "create", "description": rest}
            return {"type": "list"}

    return None


async def _dispatch_task_command(cmd: dict, *, brain_db) -> JSONResponse:
    """Route parsed task commands to handlers."""
    if cmd["type"] == "list":
        text = _handle_tasks_list(brain_db)
    elif cmd["type"] == "tail":
        text = _handle_tasks_tail(brain_db)
    elif cmd["type"] == "create":
        text = _handle_task_command(cmd["description"], brain_db)
    elif cmd["type"] == "action":
        text = _handle_task_action(cmd["action"], cmd["args"], brain_db)
    else:
        text = "Unknown task command. Try: /task <description> or /tasks"
    return _reply(text)


def _handle_task_command(description: str, brain_db) -> str:
    """Enqueue a task and return confirmation.

    Validated with the POST /task model, so chat and the API accept the same
    descriptions and both label the task as the user's."""
    try:
        body = TaskCreate(description=description)
        task = brain_db.create_task(body.description, body.priority, body.source)
    except Exception as exc:
        logger.exception("chat !task: could not queue task")
        return f"Failed to queue task: {exc}"
    return (
        f"Task queued (#{task['id']})\n"
        f"  {task['description']}\n"
        f"  Priority: {task['priority']} | Status: {task['status']}\n"
        f"{_ops_name()} will pick this up on the next heartbeat cycle."
    )


def _recently_closed(tasks: list[dict], n: int) -> list[dict]:
    """The n tasks closed most recently (completed, failed or blocked),
    newest first. list_tasks orders by priority, which is the wrong order
    for "what just happened"."""
    closed = [t for t in tasks if t["status"] in TaskStatus.RESULTS]
    closed.sort(key=lambda t: t.get("completed_at") or "", reverse=True)
    return closed[:n]


def _queue_section(title: str, tasks: list[dict]) -> list[str]:
    if not tasks:
        return []
    lines = [title]
    for t in tasks:
        src = heartbeat._operator_label() if t.get("source") == "user" else "SYS"
        lines.append(f"  [{src}] #{t['id']} [P{t['priority']}] {t['description'][:55]}")
    lines.append("")
    return lines


def _handle_tasks_list(brain_db) -> str:
    """Show the current task queue."""
    tasks = brain_db.list_tasks()
    if not tasks:
        return "Task queue is empty. Send /task <description> to add one."

    pending = [t for t in tasks if t["status"] == TaskStatus.PENDING]
    active = [t for t in tasks if t["status"] == TaskStatus.ACTIVE]
    done = sum(1 for t in tasks if t["status"] in TaskStatus.RESULTS)

    lines = [
        f"Task Queue ({len(pending)} pending, {len(active)} active, {done} done)\n"
    ]
    lines += _queue_section("NOW PROCESSING:", active)
    lines += _queue_section("QUEUED:", pending)

    recent = _recently_closed(tasks, 3)
    if recent:
        lines.append("RECENT:")
        for t in recent:
            marker = _DONE_MARKERS[t["status"]]
            lines.append(f"  {marker} #{t['id']} {t['description'][:40]}")
            if t["result"]:
                lines.append(f"     → {t['result'][:80]}")

    lines.append(
        "\nCommands: /task <desc> | /task cancel <id> | /task priority <id> <1-5>"
    )
    return "\n".join(lines)


def _handle_tasks_tail(brain_db) -> str:
    """Show the most recently closed tasks with results, newest first."""
    recent = _recently_closed(brain_db.list_tasks(), 5)
    if not recent:
        return "No finished tasks yet."
    lines = [f"Recent Tasks (last {len(recent)} finished)\n"]
    for t in recent:
        lines.append(
            f"{_DONE_MARKERS[t['status']]} #{t['id']} — {t['description'][:50]}"
        )
        if t["result"]:
            lines.append(f"   {t['result'][:120]}")
        if t["completed_at"]:
            lines.append(f"   {t['status'].capitalize()}: {t['completed_at'][:19]}")
        lines.append("")
    return "\n".join(lines)


def _handle_task_action(action: str, args: str, brain_db) -> str:
    """Handle task management subcommands: cancel, priority."""
    parts = args.strip().split(None, 1)
    task_id = parts[0] if parts else ""
    task = brain_db.get_task(task_id)

    if not task:
        return f"Task #{task_id} not found."
    if action == "cancel":
        if task["status"] in TaskStatus.DONE:
            return f"Task #{task_id} already {task['status']}."
        brain_db.cancel_task(task_id)
        return f"Task #{task_id} cancelled."
    if action == "priority":
        # isdecimal, not isdigit: int() rejects digits such as "\u00b2".
        new_p = int(parts[1]) if len(parts) > 1 and parts[1].isdecimal() else None
        if new_p is None or not 1 <= new_p <= 5:
            return f"Usage: /task priority {task_id} <1-5>"
        brain_db.update_priority(task_id, new_p)
        return f"Task #{task_id} priority set to {new_p}."
    return f"Unknown action: {action}. Try: cancel, priority"


# ─── !persona Command ──────────────────────────────────────────────
# The chat commands call the persona pipeline in-process, the same functions
# the /persona routes use. A loopback HTTP call would need the API bearer
# token and could only fail in ways the user can't act on.

# !learn is an alias for !persona (docs/tradeoffs.md TR-013).
# "/persona" is the form that works from Telegram: OpenClaw takes every
# message starting with "!" as a host-shell command. "/learn" is an OpenClaw
# built-in, so the alias stays "!learn" only.
_PERSONA_COMMANDS = frozenset({"!persona", "/persona", "!learn"})


def _extract_persona_command(msg: str) -> str | None:
    """The arguments of a !persona / !learn message, or None.

    Whole first word only, so "!personality" is not the command. The
    arguments keep the original casing.
    """
    stripped = msg.strip()
    first_word, _ = _first_token(stripped)
    if first_word not in _PERSONA_COMMANDS:
        return None
    return stripped[len(first_word) :]


async def _handle_persona_command(
    args: str, *, brain_db, profile_provider
) -> JSONResponse:
    """``profile_provider`` is the one the /persona routes use: it returns
    the active profile or raises HTTPException when none is loadable."""
    args = args.strip()
    if not args:
        return _reply("Usage: /persona <feedback> | /persona reflect")
    try:
        profile_name = profile_provider().name
    except HTTPException as exc:
        return _reply(f"Persona unavailable: {exc.detail}.")
    if args.lower() == "reflect":
        try:
            queued = await asyncio.to_thread(
                persona_api.reflect_now, brain_db, profile_name
            )
        except Exception as exc:
            logger.exception("!persona reflect failed")
            return _reply(f"Persona reflection failed: {type(exc).__name__}: {exc}")
        return _reply(
            f"Persona reflection done: {queued} proposal(s) pending. "
            "Review drafts with /tasks."
        )
    try:
        row = await asyncio.to_thread(
            persona_learning.propose,
            brain_db,
            profile_name,
            "persona",
            persona_api.Proposal.model_fields["target"].default,
            args,
            "feedback",
        )
    except ValueError as exc:
        return _reply(f"Feedback not queued: {exc}.")
    except Exception as exc:
        logger.exception("!persona propose failed")
        return _reply(f"Feedback not queued: {type(exc).__name__}: {exc}")
    return _reply(
        f"Queued persona enhancement as [DRAFT] (id {row.get('id')}). "
        "Approve via /persona/proposals/<id>/approve."
    )


async def _dispatch_persona_command(
    args: str, *, brain_db, profile_provider
) -> JSONResponse:
    """Run a !persona / !learn command."""
    return await _handle_persona_command(
        args, brain_db=brain_db, profile_provider=profile_provider
    )


# ─── !home / !net Commands ──────────────────────────────────────

HOME_NOT_CONFIGURED = HOMELAB_NOT_CONFIGURED
HOME_DO_USAGE = "Usage: /home do <domain.service> <entity_id>"
HOME_CONFIRM_USAGE = "Usage: /home confirm <6-digit code>"
HOME_OWN_MESSAGE = (
    "Send `/home do`/`/home confirm` as its own message; nothing was run."
)

_ID = r"[a-z0-9_]+\.[a-z0-9_]+"
# Actions must be the WHOLE message: a command quoted or buried in a longer
# message (forwarded text, a pasted log) must never start or confirm a call.
# Single-line on purpose ([ \t], never \s) so a newline cannot hide extra text.
# ASCII-only: Unicode ignore-case would let "\u017f" pass for "s", and \d
# accepts any script's digits.
_HOME_FLAGS = re.IGNORECASE | re.ASCII
# "/" or "!": from Telegram only "/" arrives, because OpenClaw takes every
# message starting with "!" as its host-shell shortcut (commands.bash).
_HOME_DO_RE = re.compile(rf"[!/]home[ \t]+do[ \t]+({_ID})[ \t]+({_ID})", _HOME_FLAGS)
_HOME_CONFIRM_RE = re.compile(r"[!/]home[ \t]+confirm[ \t]+([0-9]{6})", _HOME_FLAGS)
_HOME_READ_RE = re.compile(r"[!/](home|net)(?:[ \t]+(.*))?", _HOME_FLAGS)
_HOME_ACTION_WORDS = frozenset({"do", "confirm"})


def _extract_home_command(msg: str) -> tuple[str, ...] | None:
    """A parsed !home / !net command, or None.

    Returns ("do", service, entity_id), ("confirm", code), ("usage", text),
    ("home", search_text) or ("net",). Read commands match the whole message
    or its last line, like the other commands; ``do`` and ``confirm`` match
    only the whole stripped message, so on the last line they are ignored.
    """
    text = msg.strip()
    if m := _HOME_DO_RE.fullmatch(text):
        return ("do", m.group(1).lower(), m.group(2).lower())
    if m := _HOME_CONFIRM_RE.fullmatch(text):
        return ("confirm", m.group(1))
    last_line = text.rsplit("\n", 1)[-1].strip()
    if last_line != text and (
        _HOME_DO_RE.fullmatch(last_line) or _HOME_CONFIRM_RE.fullmatch(last_line)
    ):
        # Never fall through to the LLM with an action sitting in a longer
        # message: say so, and run nothing.
        return ("usage", HOME_OWN_MESSAGE)
    for candidate, whole in ((text, True), (last_line, False)):
        m = _HOME_READ_RE.fullmatch(candidate)
        if not m:
            continue
        word, arg = m.group(1).lower(), (m.group(2) or "").strip()
        if word == "net":
            return ("net",)
        first, _ = _first_token(arg)
        if first in _HOME_ACTION_WORDS:
            # Malformed action: help only when it is the entire message.
            if not whole:
                return None
            return ("usage", HOME_DO_USAGE if first == "do" else HOME_CONFIRM_USAGE)
        return ("home", arg)
    return None


async def _handle_home_command(cmd: tuple[str, ...], *, brain_db, profile) -> str:
    """Answer a !home / !net command. Deterministic text, never an LLM."""
    cfg = HomelabConfig.from_profile(profile) if profile is not None else None
    if cfg is None or not cfg.configured:
        return HOME_NOT_CONFIGURED
    cfg = homelab_service.effective_config(brain_db, cfg)
    kind = cmd[0]
    if kind == "usage":
        return cmd[1]
    now = datetime.now(UTC)
    try:
        if kind == "do":
            return await homelab_service.request_action(
                cfg, cmd[1], cmd[2], now, telegram.notify_private
            )
        if kind == "confirm":
            return await homelab_service.confirm_action(
                cfg, cmd[1], now, telegram.notify
            )
        obs = await homelab_service.live_observation(cfg, now)
        if kind == "net":
            return homelab_service.render_net_full(
                obs, homelab_service.load_state(brain_db), cfg.watch.kev_reviewed
            )
        if cmd[1]:
            return homelab_report.render_entity_search(obs, cmd[1])
        return homelab_report.render_home(obs, cfg.watch)
    except Exception as exc:
        logger.exception("!home %s failed", kind)
        return f"Homelab command failed ({type(exc).__name__}); see the workflows logs."


async def _dispatch_home_command(
    cmd: tuple[str, ...], *, brain_db, profile
) -> JSONResponse:
    text = await _handle_home_command(cmd, brain_db=brain_db, profile=profile)
    # The marker leads every reply (usage and denials too) so llm_proxy can
    # keep these turns out of the history it forwards upstream.
    return _reply(f"{HOMELAB_REPLY_MARKER}\n{text}")


# ─── /ledger (TR-022) ────────────────────────────────────────────────

# The whole stripped message, ASCII, one line: a /ledger line quoted or
# buried in longer text (a paste, a forward) must never record money.
_LEDGER_RE = re.compile(r"[!/]ledger(?:[ \t]+(\S[^\n]*))?", re.IGNORECASE | re.ASCII)


def _extract_ledger_command(msg: str) -> tuple[str, str] | None:
    """("run", args) for a whole-message /ledger, ("usage", text) when one
    leads any line of a longer message (bullets and quote marks ignored),
    else None. The proxy also uses this to keep those turns from the LLM."""
    text = msg.strip()
    # One line by str.splitlines(), not just no "\n": "\r", U+2028 and the
    # other breaks clients render as new lines would otherwise carry a
    # pasted list into the entry's note.
    lines = text.splitlines()
    if len(lines) == 1 and (m := _LEDGER_RE.fullmatch(text)):
        return ("run", (m.group(1) or "").strip())
    if any(leading_command(line) == "ledger" for line in text.splitlines()):
        return ("usage", ledger_service.OWN_MESSAGE)
    return None


def _ledger_today(profile, *, now: datetime | None = None):
    """Today in the operator's timezone: an evening entry in a US zone must
    not be dated tomorrow (UTC), since entries cannot be edited."""
    from zoneinfo import ZoneInfo

    tz = tenant_profile.operator_timezone(profile, fallback="UTC")
    return (now or datetime.now(UTC)).astimezone(ZoneInfo(tz)).date()


def _handle_ledger_command(cmd: tuple[str, str], *, brain_db, profile) -> str:
    kind, arg = cmd
    if kind == "usage":
        return arg
    return ledger_service.handle(
        arg,
        db=brain_db,
        cfg=ledger_service.LedgerConfig.from_profile(profile),
        today=_ledger_today(profile),
    )


async def _dispatch_ledger_command(
    cmd: tuple[str, str], *, brain_db, profile
) -> JSONResponse:
    text = _handle_ledger_command(cmd, brain_db=brain_db, profile=profile)
    # The marker leads every reply so llm_proxy drops these turns (and the
    # /ledger user turns) from the history it forwards upstream.
    return _reply(f"{LEDGER_REPLY_MARKER}\n{text}")
