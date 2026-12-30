"""OpenAI-compatible LLM proxy with tiered routing (models.json).

Sits between OpenClaw and the LLM providers. A chat request goes to the
preferred tier (the claude-sub subscription) alone first, unless its
breaker is open; when it does not answer, the remaining free tiers race
and the first good reply wins (streaming or not). A paid tier is used only
when the message asks for it (!paid / !claude) and the OpenRouter balance
is above the floor. Tier events are logged, not sent to Telegram.

The top layer: routes, history filtering, command dispatch and the chat
race. Tiers, their state and background calls live in `llm`. Only `app` may
import this module; everything else imports `llm`.
"""

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

import alert_catchup
import auth
import chat_commands
import embeddings
import heartbeat
import llm
import openclaw_envelope
import provider_errors
import reply_filters
import telegram
from commands import REGISTRY
from commands.registry import Ctx
from errors import describe
from homelab import HOMELAB_REPLY_MARKER
from http_body import json_object
from ledger import LEDGER_REPLY_MARKER

logger = logging.getLogger("clawrange.llm_proxy")

router = APIRouter()


# ─── Request Body Allowlist ────────────────────────────────────────

ALLOWED_BODY_FIELDS = {
    "messages",
    "temperature",
    "max_tokens",
    "top_p",
    "stop",
    "frequency_penalty",
    "presence_penalty",
    "stream",
    "tools",
    "tool_choice",
}


# ─── Auto-Retry ──────────────────────────────────────────────────

MAX_AUTO_RETRY_WAIT = 30  # seconds — max hold time before returning synthetic response
REQUEST_DEADLINE = 60  # hard ceiling for the entire chat request (seconds)


# ─── Tier Routing Hints ────────────────────────────────────────────


def _detect_tier_hint(messages: list[dict]) -> str | None:
    """Check the last user message for an explicit ``!keyword`` routing command.

    Only matches keywords prefixed with ``!`` (e.g. ``!paid``, ``!claude``,
    ``!sub``). OpenClaw's envelopes are stripped first, so a display name or
    a quoted message in its metadata never picks a tier.
    """
    text = _get_last_user_message(messages).lower()
    for keyword, tier in llm.TIER_HINTS.items():
        if re.search(rf"(?<!\S)!{re.escape(keyword)}(?![\w-])", text):
            return tier
    return None


def _wrap_json_as_sse(json_response: JSONResponse) -> StreamingResponse:
    """Wrap a non-streaming JSONResponse as SSE for clients that requested streaming.

    Converts the full JSON chat completion into token-by-token SSE chunks
    so OpenAI-compatible clients (like OpenClaw) can parse it correctly.
    """
    data = json.loads(bytes(json_response.body))
    completion_id = data.get("id", "clawrange-fallback")
    model = data.get("model", "unknown")
    first_choice = (data.get("choices") or [{}])[0]
    message = first_choice.get("message") or {}
    # Tool-call replies carry "content": null.
    content = message.get("content") or ""
    tool_calls = message.get("tool_calls") or []
    tier = data.get("_clawrange_tier", "")
    if tool_calls:
        finish_reason = "tool_calls"
    elif first_choice.get("finish_reason") == "length":
        finish_reason = "length"  # cut off at max_tokens: not a finished reply
    else:
        finish_reason = "stop"

    def _make_chunk(delta: dict, finish_reason: str | None = None) -> str:
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        if tier:
            chunk["_clawrange_tier"] = tier
        return f"data: {json.dumps(chunk)}\n\n"

    async def _generate():
        # Role chunk (no content)
        yield _make_chunk({"role": "assistant"})
        # Token-by-token content — split on space boundaries, preserve spaces
        if content:
            for i, word in enumerate(content.split(" ")):
                token = f" {word}" if i > 0 else word
                yield _make_chunk({"content": token})
        if tool_calls:
            # OpenAI streaming format: every tool call carries its index.
            yield _make_chunk(
                {"tool_calls": [{"index": i, **tc} for i, tc in enumerate(tool_calls)]}
            )
        # Final chunk
        yield _make_chunk({}, finish_reason=finish_reason)
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _content_text(content: object) -> str:
    """A message's text: the string itself, or its text parts, one per line so
    that a command which starts a part starts a line too."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [b.get("text") for b in content if isinstance(b, dict)]
        return "\n".join(str(text) for text in texts if text)
    return ""


def _user_texts(messages: list[dict]):
    """Raw user message texts, newest first, minus OpenClaw runtime context."""
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        text = _content_text(msg.get("content"))
        if not openclaw_envelope.is_runtime_context(text):
            yield text


def _get_last_user_message(messages: list[dict]) -> str:
    """Text of the last real user message, stripped of OpenClaw envelopes.

    Empty for a summary, asked for or replayed: an old command in it must not
    run again, or be answered in place of the summary."""
    for content in _user_texts(messages):
        if openclaw_envelope.is_summary(content):
            return ""
        return openclaw_envelope.strip(content)
    return ""


# ─── Single-Tier Attempt ─────────────────────────────────────────


# Replies held back as deferrals, with the tier each came from.
Deferred = list[tuple[str, JSONResponse]]


def _count_failure(tier_name: str, reasons: dict[str, str], reason: str) -> None:
    """Count a failure and keep why, for the background path too."""
    llm._record_failure(tier_name)
    reasons[tier_name] = llm._tier_failure_reason[tier_name] = reason


def _clean_choices(data: dict) -> None:
    """Sanitize every choice's text and drop provider-only fields, in place."""
    for choice in data.get("choices", []):
        msg = choice.get("message", {})
        if not msg.get("content") and msg.get("reasoning_content"):
            msg["content"] = msg["reasoning_content"]
        if "content" in msg and isinstance(msg["content"], str):
            msg["content"] = reply_filters._sanitize_response(msg["content"])
        msg.pop("reasoning", None)
        msg.pop("reasoning_content", None)
        msg.pop("reasoning_details", None)
        msg.pop("refusal", None)
        choice.pop("native_finish_reason", None)


def _accept_reply(
    tier_name: str,
    resp: httpx.Response,
    reasons: dict[str, str],
    deferred: Deferred | None,
) -> JSONResponse | None:
    """The reply in a 200, or None when it is garbled, empty or a deferral."""
    data = resp.json()
    _clean_choices(data)
    first_msg = data.get("choices", [{}])[0].get("message", {})
    first_content = first_msg.get("content") or ""
    has_tool_calls = bool(first_msg.get("tool_calls"))

    # Tool-call responses have null content — pass them through
    if has_tool_calls:
        llm._record_success(tier_name)
        data["_clawrange_tier"] = tier_name
        tool_names = [
            tc.get("function", {}).get("name", "?") for tc in first_msg["tool_calls"]
        ]
        print(
            f"[PROXY] tool_call response via {tier_name} "
            f"({len(first_msg['tool_calls'])} calls): {tool_names}",
            flush=True,
        )
        return JSONResponse(content=data)

    if reply_filters._is_garbled(first_content):
        print(f"[PROXY] garbled response from {tier_name} — skipping", flush=True)
        _count_failure(tier_name, reasons, "garbled reply")
        return None

    if not first_content.strip():
        print(
            f"[PROXY] empty response from {tier_name} after sanitization — skipping",
            flush=True,
        )
        _count_failure(tier_name, reasons, "empty reply")
        return None

    if reply_filters._is_non_answer(first_content):
        print(
            f"[PROXY] non-answer from {tier_name}: {first_content[:80]!r} — skipping",
            flush=True,
        )
        # Don't _record_failure — the provider worked fine, the content
        # was just bad. Tripping the circuit breaker would lock out a
        # working provider and force expensive paid-tier fallback.
        reasons[tier_name] = "non-answer reply"
        if deferred is not None:
            data["_clawrange_tier"] = tier_name
            deferred.append((tier_name, JSONResponse(content=data)))
        return None

    llm._record_success(tier_name)
    data["_clawrange_tier"] = tier_name
    print(
        f"[PROXY] response via {tier_name} ({len(first_content)} chars)",
        flush=True,
    )
    return JSONResponse(content=data)


def _note_rate_limit(
    tier_name: str, resp: httpx.Response, reasons: dict[str, str]
) -> tuple[str, int | None]:
    """Close the tier until its reset; returns (tier_name, reset_seconds)."""
    reset_seconds = provider_errors._get_reset_seconds(resp)
    llm._record_rate_limit(tier_name, reset_seconds)
    llm._tier_failure_reason[tier_name] = "rate-limited"
    try:
        print(
            f"[PROXY] 429 on {tier_name} — headers: {dict(resp.headers)} "
            f"body: {resp.text[:500]}",
            flush=True,
        )
    except Exception:
        pass
    reset = provider_errors._get_reset_info(resp)
    detail = provider_errors._get_rate_limit_detail(resp)
    reasons[tier_name] = "rate-limited" + (f", resets {reset}" if reset else "")
    llm._background_notify(
        tier_name,
        f"Rate limited on {tier_name}"
        + (f"\nResets {reset}" if reset else "")
        + (f"\n{detail}" if detail else ""),
    )
    return tier_name, reset_seconds


def _note_error(tier_name: str, resp: httpx.Response, reasons: dict[str, str]) -> None:
    """Any other status: a one-off bridge skip, or a counted failure."""
    if skip := provider_errors._bridge_skip(resp):
        # The tier works; this one reply did not. No breaker hit.
        print(f"[PROXY] {tier_name}: {skip}: {resp.text[:200]}", flush=True)
        reasons[tier_name] = skip
        return

    _count_failure(
        tier_name,
        reasons,
        provider_errors._BRIDGE_REASONS.get(
            provider_errors._error_code(resp), f"HTTP {resp.status_code}"
        ),
    )
    llm._tier_failure_reason[tier_name] = provider_errors._classify_failure(resp)
    llm._background_notify(
        tier_name,
        f"Error on {tier_name} (HTTP {resp.status_code}): {resp.text[:200]}",
    )


async def _call_tier(
    tier: dict, body: dict, api_key: str, reasons: dict[str, str]
) -> httpx.Response | None:
    """The tier's raw response, or None once a timeout has been counted.

    Every other error is the caller's to handle.
    """
    tier_name = tier["name"]
    non_stream_body = {**body, "stream": False}
    try:
        return await asyncio.wait_for(
            llm._call_provider(
                tier["provider"],
                tier["models"],
                non_stream_body,
                api_key,
                deadline=llm.PROVIDER_TIMEOUT,
            ),
            timeout=llm.PROVIDER_TIMEOUT,
        )
    except TimeoutError:
        _count_failure(tier_name, reasons, f"no reply within {llm.PROVIDER_TIMEOUT}s")
        llm._background_notify(tier_name, f"Timeout on {tier_name}")
        return None


async def _try_single_tier(
    tier: dict,
    body: dict,
    status_msg_id: int | None = None,
    failures: dict[str, str] | None = None,
    forced: bool = False,
    deferred: Deferred | None = None,
) -> tuple[JSONResponse | None, tuple[str, int | None] | None]:
    """Attempt one provider tier. Returns (response, rate_limit_info).

    On success: (JSONResponse, None)
    On rate limit: (None, (tier_name, reset_seconds))
    On other failure: (None, None)

    When ``failures`` is given, a failed attempt stores a short reason under
    the tier name, so the caller can say what actually went wrong.

    The half-open breaker probe is claimed here, right before the call: a
    tier that waits behind the preferred one must not hold it, and another
    request may have taken it in the meantime. ``forced`` (the message named
    this tier) tries it even while its breaker is open. A reply that reads as
    a deferral counts as no answer, but is kept in ``deferred``.
    """
    tier_name = tier["name"]
    provider_config = llm.CONFIG["providers"][tier["provider"]]
    api_key = os.getenv(provider_config["env_key"], "")
    reasons = failures if failures is not None else {}

    if not forced and llm._circuit_open(tier_name):
        reasons[tier_name] = llm._breaker_open_reason(tier_name)
        return None, None

    if status_msg_id:
        llm._spawn_background(telegram.send_typing())
        llm._spawn_background(
            telegram.edit_status(status_msg_id, f"\u23f3 {tier['description']}")
        )

    try:
        resp = await _call_tier(tier, body, api_key, reasons)
        if resp is None:
            return None, None
        if resp.status_code == 200:
            return _accept_reply(tier_name, resp, reasons, deferred), None
        if provider_errors._is_rate_limited(resp):
            return None, _note_rate_limit(tier_name, resp, reasons)
        _note_error(tier_name, resp, reasons)
        return None, None

    except httpx.HTTPError as exc:
        _count_failure(tier_name, reasons, f"network error ({type(exc).__name__})")
        llm._background_notify(
            tier_name, f"Network error on {tier_name}: {describe(exc)}"
        )
        return None, None
    except (ValueError, IndexError, KeyError, TypeError, AttributeError) as exc:
        # A 200 with a non-JSON body, an empty/odd `choices`, or a non-dict
        # payload is a broken provider: count it against the breaker.
        logger.warning(
            "tier %s returned a malformed response: %s: %s",
            tier_name,
            type(exc).__name__,
            exc,
        )
        _count_failure(tier_name, reasons, "malformed reply")
        return None, None
    finally:
        # Ours to give back: a call ends (PROVIDER_TIMEOUT) well before a
        # breaker that tripped meanwhile could hand the probe to someone else.
        llm._release_probe(tier_name)


# ─── Proxy Endpoint ───────────────────────────────────────────────


@router.post("/v1/embeddings")
async def create_embeddings(
    request: Request,
    authorization: str | None = Header(None),
):
    """OpenAI-compatible embeddings via OpenRouter, for any bearer-token client.

    OpenClaw's own memory search is off (memory provider "none"), so it is
    not a built-in caller. Always uses the configured model
    (embeddings.config) so vectors stay comparable; the claude-sub bridge
    serves chat only.
    """
    # Auth check — same PROXY_AUTH_TOKEN gate as chat completions
    if not auth.bearer_ok(authorization, auth.PROXY_AUTH_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized")

    raw_body = await json_object(request)
    inputs = raw_body.get("input")
    if not inputs:
        raise HTTPException(status_code=400, detail="input is required")

    cfg = embeddings.config()
    if not cfg.api_key:
        raise HTTPException(
            status_code=503,
            detail="embeddings provider not configured (set OPENROUTER_API_KEY)",
        )
    batch = inputs if isinstance(inputs, list) else [inputs]
    try:
        resp = await embeddings.request(batch, cfg)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"embeddings upstream error: {describe(exc)}"
        )

    if resp.status_code != 200:
        raise HTTPException(
            status_code=resp.status_code,
            detail=f"embeddings upstream {resp.status_code}: {resp.text[:300]}",
        )
    return JSONResponse(content=resp.json())


_HELP_COMMANDS = frozenset(
    {"!help", "/help", "help", "help?", "!commands", "/commands"}
)

_TIER_COMMANDS = frozenset(
    {
        "/tier",
        "!tier",
        "tier",
        "tier?",
        "tier status",
        "/status",
        "!status",
        "status",
        "status?",
        "claw status",
        "clawstatus",
        "proxy status",
        "proxy?",
        "which tier",
        "what tier",
        "what's the status",
        "whats the status",
        "what is the status",
        "what's the status?",
        "whats the status?",
        "what is the status?",
        "whats your status",
        "what's your status",
        "whats your status?",
        "what's your status?",
        "your status",
        "your status?",
    }
)

_CONFIRM_CODE_RE = re.compile(
    r"([!/]home\s+confirm\s+)\S+"
)  # one-time codes stay out of logs
# Wider than the command itself: any mention hides the line from the log.
_LEDGER_MENTION_RE = re.compile(r"[!/]ledger\b", re.IGNORECASE)
# The marker lines that lead code-answered replies: /home and /net replies carry
# attacker-chosen names, /ledger replies the operator's money (TR-022), and
# registered commands declare their own. /commands/run drops the leading one.
_REPLY_MARKERS = tuple(
    dict.fromkeys((HOMELAB_REPLY_MARKER, LEDGER_REPLY_MARKER, *REGISTRY.markers()))
)
# Assistant history turns containing these are our own synthetic replies or
# hallucinated tool syntax; they are stripped before the next request.
_POISON_MARKERS: tuple[str, ...] = (
    "temporarily on pause",
    "took too long to respond",
    "<exec",
    "[[exec",
    "<tool_call",
    *_REPLY_MARKERS,
)

# Appended as a TRAILING system message. LLMs weight instructions near the
# end of context most heavily: at the start (where soul.md lives) it gets
# lost, after the last user message the model sees it right before
# generating.
#
# Always injected, even when tools are present. Free-tier upstream models
# (the racing default) often get OpenAI tool schemas but don't actually
# support function calling — they invent fake <tool_call:paste>...XML
# that the proxy then strips, leaving the user with empty replies. The
# tools wording tells the model to either use the OpenAI tool-call format
# properly or answer in plain text — never improvise XML.
_ANTI_HALLUCINATION_TOOLS = (
    "[SYSTEM] If you need a tool, emit a real OpenAI tool_call object — "
    "never XML tags, bracket syntax, or <tool_call:NAME> blocks. "
    "Hallucinated tool syntax is stripped and the response is retried "
    "on another tier. If no tool fits, answer in plain text from your "
    "knowledge and conversation context."
)
_ANTI_HALLUCINATION_PLAIN = (
    "[SYSTEM] Respond now in plain text. "
    "No startup sequences. No initialization steps. "
    "Never output XML tags, bracket syntax, or tool_call blocks — "
    "those are not real tools and will be stripped. "
    "Answer directly using your knowledge and conversation context."
)


# TR-024: OpenClaw sees no host files except what the owner granted. Say so
# on every turn, so the model asks for a grant instead of guessing contents.
_FILE_ACCESS_HINT = (
    "You cannot see the owner's computer. Files the owner granted are in "
    "granted/ in your workspace; read granted/INDEX.md for the list. If you "
    "need a file that is not there, ask the owner to run `make grant "
    "P=<path>` on the host, and never guess what a file contains."
)


TASK_OWN_MESSAGE = "Send `/task` as its own message; nothing was changed."
PRIVATE_PASTE = (
    "This repeats a private message (ledger, home or lists), so I did not pass "
    "it to a model. Ask again without that text."
)


def _private_paste_reply(text: str) -> JSONResponse:
    """The refusal of a private reply the user sent on as their own message.

    It has a marker itself, so it leaves the history with that message."""
    marker = next((m for m in _REPLY_MARKERS if m in text), HOMELAB_REPLY_MARKER)
    return chat_commands._reply(f"{marker}\n{PRIVATE_PASTE}")


def _queued_command_reply(text: str) -> JSONResponse | None:
    """The refusal of a private command that is not the last of several
    messages OpenClaw joined into one turn: none of them runs it, and a
    model must not see it."""
    *earlier, last = openclaw_envelope.queued(text) or [""]
    if not _is_private_command(text):
        earlier.append(last)
    for part in earlier:
        if hit := REGISTRY.match(part):
            return chat_commands._reply(
                f"{hit.command.marker}\n{hit.command.own_message}"
            )
        if _is_private_command(part):
            return chat_commands._reply(
                f"{HOMELAB_REPLY_MARKER}\n{chat_commands.HOME_OWN_MESSAGE}"
            )
    return None


async def _registry_reply(last_user_msg: str, state: Any) -> JSONResponse | None:
    """The reply of a registered command (commands/), or None for no match."""
    reply = await REGISTRY.dispatch(
        last_user_msg,
        Ctx(
            brain_db=state.brain_db,
            profile=getattr(state, "profile", None),
            scheduler=getattr(state, "scheduler", None),
        ),
    )
    return None if reply is None else chat_commands._reply(reply)


@dataclass(frozen=True)
class _UnregisteredCommands:
    """The parsed task, marketing and persona commands of one message.

    They predate the registry and take the whole message as their text.
    """

    task: dict | None
    marketing: dict | None
    persona: str | None

    @classmethod
    def found_in(cls, message: str) -> "_UnregisteredCommands":
        return cls(
            task=chat_commands._extract_task_command(message),
            marketing=chat_commands._extract_marketing_command(message),
            persona=chat_commands._extract_persona_command(message),
        )

    @property
    def own_the_text(self) -> bool:
        return (
            self.task is not None
            or self.marketing is not None
            or self.persona is not None
        )


async def _unregistered_reply(
    commands: _UnregisteredCommands, last_user_msg: str, state: Any
) -> JSONResponse | None:
    """The reply to a task, marketing or persona command, or None."""
    # Intercept !task commands — enqueue, list, cancel, reprioritize. On the
    # last line of other text only a read runs: that text may be quoted, so
    # a write is refused, and never handed to a model (TR-027).
    task_action = commands.task
    if task_action is None:
        raw_last_line = last_user_msg.rstrip().rsplit("\n", 1)[-1].strip()
        task_action = chat_commands._extract_task_command(raw_last_line)
        if task_action is not None and task_action["type"] not in ("list", "tail"):
            return chat_commands._reply(TASK_OWN_MESSAGE)
    if task_action is not None:
        return await chat_commands._dispatch_task_command(
            task_action, brain_db=state.brain_db
        )

    # Intercept marketing commands (/sched, /scan, /projects, /marketing)
    if commands.marketing is not None:
        return await chat_commands._dispatch_marketing_command(
            commands.marketing,
            brain_db=state.brain_db,
            scheduler=getattr(state, "scheduler", None),
        )

    # Intercept !persona / !learn (alias, TR-013) — explicit feedback and
    # on-demand reflection
    if commands.persona is not None:
        return await chat_commands._dispatch_persona_command(
            commands.persona,
            brain_db=state.brain_db,
            profile_provider=state.profile_provider,
        )
    return None


async def _answer_by_code(
    last_user_msg: str, state: Any, *, heartbeat_ok: bool
) -> JSONResponse | None:
    """The reply to a chat command (or, with ``heartbeat_ok``, a heartbeat),
    or None when the message is for the LLM.

    The one interception path: OpenClaw's Telegram turns reach it through
    /v1/chat/completions and the Claude connector through POST
    /commands/run, so a command behaves the same from either, whole-message
    rules and the /home confirmation round trip included. Chat commands and
    the heartbeat work on the serving app's brain, profile and scheduler,
    never on a module global.
    """
    brain_db = state.brain_db
    msg_lower = last_user_msg.lower().strip()

    # Intercept /ledger first: money and client aliases, answered by code only.
    # A /ledger line inside any other message refuses the whole message, so it
    # never becomes a task, a Home Assistant item or a prompt (TR-022).
    ledger_cmd = chat_commands._extract_ledger_command(last_user_msg)
    if ledger_cmd is not None:
        return await chat_commands._dispatch_ledger_command(
            ledger_cmd,
            brain_db=brain_db,
            profile=getattr(state, "profile", None),
        )

    # Before any command that would store the text or hand it to a model.
    if _is_pasted_reply(openclaw_envelope.own_text(last_user_msg)):
        return _private_paste_reply(last_user_msg)
    if refused := _queued_command_reply(last_user_msg):
        return refused

    # A list pasted below /todo or /shop owns all its lines: none of them may
    # fall through to the last-line checks below ("status" is an item here).
    if REGISTRY.takes_lines_below(last_user_msg):
        pasted = await _registry_reply(last_user_msg, state)
        if pasted is not None:
            return pasted

    unregistered = _UnregisteredCommands.found_in(last_user_msg)

    # Intercept !help and /tier, also on the last line (the text above it may
    # be an envelope we do not know). Not below a command that takes the whole
    # message: its last line is part of its text.
    asked = "" if unregistered.own_the_text else msg_lower.rsplit("\n", 1)[-1].strip()
    if asked in _HELP_COMMANDS:
        return chat_commands._handle_help()

    if asked in _TIER_COMMANDS:
        return await chat_commands._handle_tier_command()

    # Intercept heartbeat messages — run checks in Python instead of LLM
    if heartbeat_ok and heartbeat._is_heartbeat(last_user_msg):
        print("[PROXY] heartbeat intercepted — running checks in Python", flush=True)
        return await heartbeat._handle_heartbeat(
            brain_db=brain_db, profile=getattr(state, "profile", None)
        )

    reply = await _unregistered_reply(unregistered, last_user_msg, state)
    if reply is not None:
        return reply

    # Registered chat commands (commands/): one matcher, one dispatch. This
    # sits where /todo was evaluated before the registry, so a legacy command
    # whose text ends in a /todo line (`/task x\n/todo`) keeps precedence.
    registered = await _registry_reply(last_user_msg, state)
    if registered is not None:
        return registered

    # Intercept !home / !net: answered from live homelab state by
    # deterministic code. Hostnames and entity names are attacker-chosen,
    # so these never reach an LLM.
    home_cmd = chat_commands._extract_home_command(last_user_msg)
    if home_cmd is not None:
        return await chat_commands._dispatch_home_command(
            home_cmd,
            brain_db=brain_db,
            profile=getattr(state, "profile", None),
        )
    return None


COMMAND_TEXT_MAX = 8000
LEDGER_REFUSED = (
    "The ledger is Telegram only: its replies never reach a model (TR-022)."
)


def _log_command(text: str, where: str, suffix: str = "") -> None:
    """Log a message with confirmation codes and /ledger details hidden.

    The one redaction both routes use, so a new secret pattern is hidden
    everywhere at once.
    """
    shown = _CONFIRM_CODE_RE.sub(r"\1******", text.lower().strip()[:200])
    if (
        _LEDGER_MENTION_RE.search(text)
        or chat_commands._extract_ledger_command(text) is not None
    ):
        shown = "/ledger <redacted>"  # money and client aliases stay out of logs
    print(f"[PROXY] {where}: {shown!r}{suffix}", flush=True)


@router.post("/commands/run")
async def run_command(
    request: Request,
    authorization: str | None = Header(None),
):
    """Run one chat command exactly as a Telegram message would (TR-031).

    For the Claude connector, which has no Telegram chat. Text that is not a
    command never reaches an LLM and comes back ``handled: false``; a
    command that uses one itself (``/scan web``, ``/persona reflect``, a
    schedule run) still does. The heartbeat message is not a command here.
    ``/home do`` still sends its confirmation code to Telegram only, never
    into this reply.
    """
    if not auth.bearer_ok(authorization, auth.PROXY_AUTH_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized")
    raw = await json_object(request)
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(status_code=400, detail="text must be a non-empty string")
    if len(text) > COMMAND_TEXT_MAX:
        raise HTTPException(
            status_code=400, detail=f"text is longer than {COMMAND_TEXT_MAX}"
        )
    # The same normalization a Telegram turn gets.
    message = _get_last_user_message([{"role": "user", "content": text}])
    _log_command(message, "command via /commands/run")
    # The ledger is the owner's money: its amounts and client aliases never
    # reach a model (TR-022), and this route's replies go into Claude's
    # context. Refused before any dispatch, so nothing is read or written.
    if chat_commands._extract_ledger_command(message) is not None:
        raise HTTPException(status_code=403, detail=LEDGER_REFUSED)
    resp = await _answer_by_code(message, request.app.state, heartbeat_ok=False)
    if resp is None:
        return {"handled": False, "reply": None}
    data = json.loads(bytes(resp.body))
    reply = data["choices"][0]["message"]["content"]
    first, sep, rest = reply.partition("\n")
    if sep and first.strip() in _REPLY_MARKERS:
        reply = rest
    return {"handled": True, "reply": reply}


def _is_private_command(text: str) -> bool:
    """A user message that code answers and no model may see: /ledger, /home,
    /net or a registered command."""
    return (
        chat_commands._extract_ledger_command(text) is not None
        or REGISTRY.match(text) is not None
        or chat_commands._extract_home_command(text) is not None
    )


_PRIVATE_WORDS = frozenset({"ledger", "home", "net"}) | REGISTRY.words()


def _starts_private_command(line: str) -> bool:
    return chat_commands.leading_command(line) in _PRIVATE_WORDS


def _has_marker(text: str) -> bool:
    return any(marker in text for marker in _REPLY_MARKERS)


def _is_pasted_reply(text: str) -> bool:
    """The user's own text that holds a private reply, known by its marker: at
    the start of a line, or with a number behind it. A question about the
    marker ("what does [ledger] mean?") is neither."""
    for line in text.splitlines():
        at = min((i for m in _REPLY_MARKERS if (i := line.find(m)) >= 0), default=-1)
        if at >= 0 and (
            not any(ch.isalnum() for ch in line[:at])
            or any(ch.isdigit() for ch in line[at:])
        ):
            return True
    return False


def _is_poisoned(msg: dict) -> bool:
    """An assistant turn no model should see again.

    Either it holds one of _POISON_MARKERS (synthetic replies, private
    replies, invented tool syntax), also when its content is a list of text
    parts, or it defers instead of answering (_is_non_answer), which would
    teach the model to defer again. A turn with tool_calls is always kept:
    its tool results would be orphaned, and providers reject that history
    with a 400.
    """
    if msg.get("role") != "assistant" or msg.get("tool_calls"):
        return False
    content = msg.get("content")
    text = _content_text(content)
    return any(marker in text for marker in _POISON_MARKERS) or (
        isinstance(content, str) and reply_filters._is_non_answer(content)
    )


# Schedules whose messages name what is in the house.
_HOMELAB_KINDS = ("homelab_watch", "homelab_report")
# As long as the alert log keeps a message, and more rows than that holds.
_ALERT_HOURS, _ALERT_ROWS = 30 * 24, 500


def _homelab_alerts(brain_db: Any) -> list[str]:
    """What the homelab watch and report sent to Telegram.

    These messages have no marker and are no turn of the conversation, so when
    the user replies to one, only the alert log says what is quoted (TR-019).
    A schedule sends under its own id. The catch-up summary repeats others."""
    senders = {"homelab", *_HOMELAB_KINDS} | {
        row["id"] for row in brain_db.list_schedules() if row["kind"] in _HOMELAB_KINDS
    }

    def sent_by(source: str) -> list[str]:
        rows = brain_db.list_alerts(
            hours=_ALERT_HOURS, limit=_ALERT_ROWS, source=source
        )
        return [row["text"] for row in rows]

    named = [f", {s[: alert_catchup.SOURCE_CHARS]}: " for s in senders]
    summed_up = [
        text
        for text in sent_by(alert_catchup.SOURCE)
        if any(name in text for name in named)
    ]
    return [text for s in sorted(senders) for text in sent_by(s)] + summed_up


def _known_private(messages: list[dict], alerts: list[str]) -> openclaw_envelope.Known:
    """What the messages of one request, and the alert log, say is private."""
    replies: list[str] = []
    commands: list[str] = []
    shown: list[str] = []

    def note(text: str, by_user: bool) -> None:
        if not by_user:
            (replies if _has_marker(text) else shown).append(text)
            return
        text = openclaw_envelope.strip(text)
        if _is_pasted_reply(own := openclaw_envelope.own_text(text)):
            replies.append(own)
        commands.extend(
            part
            for part in [text, *openclaw_envelope.queued(text)]
            if _is_private_command(part)
        )

    for msg in messages:
        text = _content_text(msg.get("content"))
        if msg.get("role") == "assistant":
            note(text, by_user=False)
        elif msg.get("role") == "user":
            for label, body in openclaw_envelope.summary_entries(text):
                note(body, openclaw_envelope.is_user_entry(label))
            if not openclaw_envelope.is_summary(text):
                note(text, by_user=True)
    return openclaw_envelope.known(
        marker=_has_marker,
        pasted=_is_pasted_reply,
        command=_is_private_command,
        command_line=_starts_private_command,
        replies=replies,
        alerts=alerts,
        commands=commands,
        shown=shown,
    )


def _forwardable_turn(msg: dict, known: openclaw_envelope.Known) -> dict | None:
    """The message as a model may see it, or None when it may see none of it.

    A user turn loses the private messages it quotes. It goes as a whole when
    code answered it, or when it is itself a private reply or alert."""
    if msg.get("role") != "user":
        return None if _is_poisoned(msg) else msg
    text = _get_last_user_message([msg])
    if _is_private_command(text) or known.repeats(openclaw_envelope.own_text(text)):
        return None
    content = msg.get("content")
    if isinstance(content, str):
        return {**msg, "content": openclaw_envelope.without_private(content, known)}
    if isinstance(content, list):
        parts = [
            {**part, "text": openclaw_envelope.without_private(part["text"], known)}
            if isinstance(part, dict) and isinstance(part.get("text"), str)
            else part
            for part in content
        ]
        return {**msg, "content": parts}
    return msg


def _forwardable_history(
    messages: list[dict], known: openclaw_envelope.Known | None = None
) -> list[dict]:
    """The chat history a model may see: no turn that a private command or its
    reply made (money, lists, homelab names), none of their text or of a
    homelab alert quoted in another turn, and no poisoned assistant turn.
    Turns of other commands, such as /task, stay."""
    known = known or _known_private(messages, [])
    turns = (_forwardable_turn(m, known) for m in messages)
    return [turn for turn in turns if turn is not None]


def _forwardable_body(
    raw_body: dict, messages: list[dict], known: openclaw_envelope.Known
) -> dict:
    """The request body a provider gets: allowed fields only, the history a
    model may see, and our reminder as its last message."""
    messages = _forwardable_history(messages, known)

    # Allowlist body fields
    body = {k: v for k, v in raw_body.items() if k in ALLOWED_BODY_FIELDS}
    body["messages"] = messages

    # Inject anti-hallucination reinforcement as a TRAILING system message
    # (see _ANTI_HALLUCINATION_* for why it goes last and why it is always
    # injected, tools or not).
    reminder = (
        _ANTI_HALLUCINATION_TOOLS if body.get("tools") else _ANTI_HALLUCINATION_PLAIN
    )
    if hints := REGISTRY.llm_hints():
        reminder = f"{reminder}\n{hints}"
    reminder = f"{reminder}\n{_FILE_ACCESS_HINT}"
    messages.append({"role": "system", "content": reminder})
    return body


@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    authorization: str | None = Header(None),
):
    # Auth check — fails closed when PROXY_AUTH_TOKEN is unset
    if not auth.bearer_ok(authorization, auth.PROXY_AUTH_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized")

    raw_body = await json_object(request)
    messages = raw_body.get("messages", [])
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        raise HTTPException(
            status_code=400, detail="messages must be a list of objects"
        )
    is_stream = raw_body.get("stream", False)

    # Intercept status commands before they hit the LLM
    last_user_msg = _get_last_user_message(messages)
    _log_command(last_user_msg, "extracted msg", f" stream={is_stream}")

    # Chat commands and the heartbeat are answered by code, never an LLM.
    answered = await _answer_by_code(
        last_user_msg, request.app.state, heartbeat_ok=True
    )
    if answered is not None:
        return _wrap_json_as_sse(answered) if is_stream else answered

    known = _known_private(messages, _homelab_alerts(request.app.state.brain_db))
    if known.repeats(openclaw_envelope.own_text(last_user_msg)):
        refused = _private_paste_reply(last_user_msg)
        return _wrap_json_as_sse(refused) if is_stream else refused
    body = _forwardable_body(raw_body, messages, known)

    # Tier routing — explicit !keyword overrides, otherwise race all free tiers
    forced_tier = _detect_tier_hint(body["messages"])
    if forced_tier:
        print(f"[PROXY] tier hint detected: {forced_tier}", flush=True)
    else:
        print(
            "[PROXY] no tier hint — preferred tier first, then the free race",
            flush=True,
        )

    # Show typing indicator and send a transient status message
    llm._spawn_background(telegram.send_typing())
    status_msg_id = await telegram.send_status("\u23f3")

    # Always use non-streaming internally for full sanitization + garbled
    # detection, then re-wrap as SSE if the client requested streaming.
    # Hard deadline prevents the proxy from blocking OpenClaw indefinitely.
    deferred: Deferred = []
    try:
        result = await asyncio.wait_for(
            _handle_non_streaming(
                body, forced_tier, status_msg_id=status_msg_id, deferred=deferred
            ),
            timeout=REQUEST_DEADLINE,
        )
    except TimeoutError:
        logger.warning("Request exceeded %ds deadline", REQUEST_DEADLINE)
        result = (
            deferred[0][1]
            if deferred
            else llm._synthetic_response(
                "I took too long to respond — the LLM providers might be slow. "
                "Please try again in a moment."
            )
        )
    finally:
        # Remove the status message — OpenClaw delivers the real response.
        # In a finally so an error never strands the "⏳" message.
        if status_msg_id:
            try:
                await asyncio.wait_for(telegram.delete_message(status_msg_id), 5)
            except Exception as exc:
                logger.warning("status message delete failed: %s", describe(exc))

    return _wrap_json_as_sse(result) if is_stream else result


async def _available_tiers(
    forced_tier: str | None,
) -> tuple[list[dict], dict[str, str]]:
    """The tiers this request may call, and why each other one is skipped.

    A tier with no key, no URL or no OpenRouter credit is left out silently.
    """
    available: list[dict] = []
    failures: dict[str, str] = {}
    for tier in llm.CONFIG["tiers"]:
        tier_name = tier["name"]
        if forced_tier and tier_name != forced_tier:
            continue
        provider = tier["provider"]
        provider_config = llm.CONFIG["providers"][provider]
        api_key = os.getenv(provider_config["env_key"], "")
        if not api_key:
            continue
        if provider not in llm.PROVIDER_URLS:
            continue
        if provider == "openrouter":
            remaining = await llm._check_openrouter_balance()
            # A zero/negative balance blocks every OpenRouter model —
            # free-tier included — with 402 payment-required errors. Skip
            # the whole provider so claude-sub carries traffic instead of
            # every request stalling through failed OpenRouter attempts.
            if remaining is not None and remaining <= 0:
                await llm._balance_guard_alert(remaining)
                continue
        # Paid tiers are opt-in per message (!paid / !claude), never raced.
        if tier.get("paid") and not forced_tier:
            continue
        if tier.get("paid") and provider == "openrouter":
            remaining = await llm._check_openrouter_balance()
            # An unknown balance (lookup never succeeded or failing) denies
            # paid: the floor exists to protect credit we cannot see.
            if remaining is None or remaining <= llm.OPENROUTER_BALANCE_FLOOR:
                state = "cannot be confirmed as" if remaining is None else "is not"
                failures[tier_name] = (
                    f"OpenRouter balance {llm.describe_balance()} {state} above "
                    f"the ${llm.OPENROUTER_BALANCE_FLOOR:.2f} paid floor"
                )
                continue
        # Read-only: _try_single_tier claims the half-open probe when it calls.
        # A tier the message names is tried whatever its breaker says.
        if not forced_tier and llm._circuit_open(tier_name, probe=False):
            failures[tier_name] = llm._breaker_open_reason(tier_name)
            continue
        available.append(tier)
    return available, failures


# (tier name, seconds until its rate limit resets, None when unknown)
RateLimits = list[tuple[str, int | None]]


async def _race_tiers(
    tiers: list[dict],
    body: dict,
    status_msg_id: int | None,
    failures: dict[str, str],
    resets: RateLimits,
    deferred: Deferred,
    forced: bool = False,
) -> JSONResponse | None:
    """Call every tier at once; the first good reply wins, the rest are
    cancelled. None when none answered: ``failures`` and ``resets`` then hold
    each tier's reason and rate limit."""
    tasks = {
        asyncio.create_task(
            _try_single_tier(tier, body, status_msg_id, failures, forced, deferred),
            name=f"tier:{tier['name']}",
        ): tier["name"]
        for tier in tiers
    }
    if tasks:
        print(f"[PROXY] racing {len(tasks)} tiers: {list(tasks.values())}", flush=True)

    try:
        pending = set(tasks.keys())
        while pending:
            done, pending = await asyncio.wait(
                pending,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                try:
                    response, rl_info = task.result()
                except Exception:
                    logger.exception("Unexpected error in tier %s", tasks[task])
                    continue
                if response is not None:
                    winner = tasks[task]
                    await llm._notify_tier_change(winner)
                    return response
                if rl_info is not None:
                    resets.append(rl_info)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
    return None


def _retry_wait(resets: RateLimits) -> int | None:
    """Seconds to wait for the soonest known reset, None if not worth it."""
    known = [secs for _, secs in resets if secs is not None]
    if not known:
        return None
    wait = max(min(known), 2)  # at least 2s to avoid hammering
    return wait if wait <= MAX_AUTO_RETRY_WAIT else None


async def _wait_for_reset(
    wait: int, resets: RateLimits, status_msg_id: int | None
) -> None:
    """Hold the request until the soonest reset, then reopen those tiers."""
    print(f"[PROXY] auto-retrying in {wait}s", flush=True)
    llm._background_notify(
        "auto-retry", f"All tiers rate-limited — auto-retrying in {wait}s"
    )
    if status_msg_id:
        llm._spawn_background(
            telegram.edit_status(
                status_msg_id, f"\u23f3 Rate limited — retrying in {wait}s"
            )
        )
    await asyncio.sleep(wait)
    # Only tiers whose reset window has elapsed by now; a tier with a longer
    # (or unknown) reset stays tripped.
    for name, secs in resets:
        if secs is not None and secs <= wait:
            llm._circuit_state.pop(name, None)


def _retry_advice(forced: bool) -> str:
    """What to do about a missing answer; a forced tier was the user's choice."""
    if forced:
        return "Try again later."
    return (
        "Add !paid at the end of your message to use the paid tier, or try again later."
    )


def _no_answer_reply(raced: dict[str, str], forced: bool) -> JSONResponse:
    """What the user reads when every tier called has failed."""
    retry = _retry_advice(forced)
    if all(why.startswith("rate-limited") for why in raced.values()):
        return llm._synthetic_response(
            f"I'm temporarily on pause — the API tiers are rate-limited right now. "
            f"{retry}"
        )
    return llm._synthetic_response(
        f"I'm temporarily on pause — no tier answered ({llm._failure_summary(raced)}). "
        f"{retry}"
    )


async def _handle_non_streaming(
    body: dict,
    forced_tier: str | None = None,
    _attempt: int = 0,
    status_msg_id: int | None = None,
    deferred: Deferred | None = None,
) -> JSONResponse:
    """Handle non-streaming requests: preferred tier first, then a race.

    A preferred tier (the Claude subscription) that is available answers
    alone, so its quota is spent only on replies it actually serves. If it
    fails (usage limit, busy, error), the remaining free tiers race: they
    are dispatched together and the first success wins, so their timeouts
    do not compound. A usage limit trips the preferred tier's breaker at
    once, so while it lasts requests go straight to the race.

    ``deferred`` collects replies that read as a deferral. The first one is
    returned when no tier gives a better answer: the filter guesses, and a
    guess must not turn an answer into an outage message.
    """
    deferred = [] if deferred is None else deferred
    forced = forced_tier is not None
    available, failures = await _available_tiers(forced_tier)
    if not available:
        print(f"[PROXY] no tiers available: {failures}", flush=True)
        return llm._synthetic_response(
            "I'm temporarily on pause — no LLM tiers are available right now"
            + (f" ({llm._failure_summary(failures)})" if failures else "")
            + f". {_retry_advice(forced)}"
        )

    called = [t["name"] for t in llm._preferred_first(available)]
    resets: RateLimits = []
    for tier in [t for t in available if t.get("preferred")]:
        available.remove(tier)
        response, rl_info = await _try_single_tier(
            tier, body, status_msg_id, failures, forced, deferred
        )
        if response is not None:
            await llm._notify_tier_change(tier["name"])
            return response
        if rl_info is not None:
            resets.append(rl_info)
        print(f"[PROXY] preferred {tier['name']} did not answer, racing the rest")

    winner = await _race_tiers(
        available, body, status_msg_id, failures, resets, deferred, forced
    )
    if winner is not None:
        return winner
    if deferred:
        tier_name, response = deferred[0]
        await llm._notify_tier_change(tier_name)
        return response

    if _attempt == 0 and (wait := _retry_wait(resets)) is not None:
        await _wait_for_reset(wait, resets, status_msg_id)
        return await _handle_non_streaming(
            body,
            forced_tier,
            _attempt=1,
            status_msg_id=status_msg_id,
            deferred=deferred,
        )

    print(f"[PROXY] all tiers exhausted: {failures}", flush=True)
    return _no_answer_reply(
        {name: failures.get(name, "failed") for name in called}, forced
    )
