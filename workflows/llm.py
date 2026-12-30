"""The LLM provider layer: tiers, breaker, balance guard, background calls.

Holds the models.json config, all tier state (breaker, balance, last tier,
failure notes), the one provider call, and the background and web-search
calls. Read and patch its names here, as `llm.name`. It must never import
`llm_proxy`, `heartbeat` or `chat_commands`: they sit on top of it.
"""

import asyncio
import json
import logging
import os
import re
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import httpx
from fastapi.responses import JSONResponse

import provider_errors
import telegram
import tenant_profile
from errors import describe

logger = logging.getLogger("clawrange.llm_proxy")

# ─── Tier Tracking ───────────────────────────────────────────────

_last_tier_used: str | None = None

# ─── Config Loading (once at startup) ─────────────────────────────

MODELS_CONFIG_PATH = Path(__file__).parent / "models.json"


def _load_config() -> dict:
    with open(MODELS_CONFIG_PATH) as f:
        return json.load(f)


def _validate_config(cfg: dict, hints: dict[str, str]) -> None:
    """Fail at import, not at first request, on a broken models.json.

    Checks: tier names are unique, every tier names a configured provider
    with models, every provider has a base_url and env_key, the search
    block names a real provider, and every routing hint targets a tier.
    """
    providers = cfg.get("providers") or {}
    for name, p in providers.items():
        for key in ("base_url", "env_key"):
            if not p.get(key):
                raise ValueError(f"models.json: provider {name!r} has no {key}")
    names: set[str] = set()
    for tier in cfg.get("tiers") or []:
        name = tier.get("name")
        if not name or name in names:
            raise ValueError(f"models.json: duplicate or empty tier name {name!r}")
        names.add(name)
        if tier.get("provider") not in providers:
            raise ValueError(
                f"models.json: tier {name!r} uses unknown provider "
                f"{tier.get('provider')!r}"
            )
        if not tier.get("models"):
            raise ValueError(f"models.json: tier {name!r} lists no models")
        if tier.get("preferred") and tier.get("paid"):
            raise ValueError(f"models.json: paid tier {name!r} cannot be preferred")
    search = cfg.get("search")
    if search and (search.get("provider") not in providers or not search.get("models")):
        raise ValueError("models.json: search block needs a known provider and models")
    for keyword, target in hints.items():
        if target not in names:
            raise ValueError(f"tier hint !{keyword} targets unknown tier {target!r}")


CONFIG = _load_config()


# ─── Circuit Breaker State ─────────────────────────────────────────

_circuit_state: dict[str, dict] = {}
CIRCUIT_FAILURE_THRESHOLD = 3
CIRCUIT_COOLDOWN_SECONDS = 60
# A rate limit keeps the tier closed until its reset, but never longer than
# this: a reset read from an error text can be wrong.
RATE_LIMIT_MAX_CLOSED = 3600
# The subscription names no reset time and its limits last hours; each try
# costs a claude start-up before the free tiers get the message.
PREFERRED_LIMIT_CLOSED = 600


def _circuit_open(tier_name: str, probe: bool = True) -> bool:
    """Check if a tier's circuit breaker is open (should be skipped).

    After the cooldown the breaker is half-open: exactly one caller is let
    through as a probe (``probe=True`` claims it). A failure during the probe
    re-trips immediately (the failure count is still at threshold); a success
    closes the breaker. ``probe=False`` is a read-only status check that
    never claims the probe slot. Claim only right before the call, and give
    the slot back with ``_release_probe`` when the call ends. After a rate
    limit the cooldown lasts until ``open_until``.
    """
    state = _circuit_state.get(tier_name)
    if not state:
        return False
    if state["failures"] < CIRCUIT_FAILURE_THRESHOLD:
        return False
    now = time.monotonic()
    if now - state["last_failure"] < CIRCUIT_COOLDOWN_SECONDS:
        return True
    if now < state.get("open_until", 0.0):
        return True
    # Half-open: one probe at a time (a probe that never reports back is
    # considered lost after another cooldown).
    probe_at = state.get("probe_at")
    if probe_at is not None and now - probe_at < CIRCUIT_COOLDOWN_SECONDS:
        return True
    if probe:
        state["probe_at"] = now
    return False


def _awaiting_retry(tier_name: str) -> bool:
    """True when a tripped tier may be tried again but has not answered yet."""
    state = _circuit_state.get(tier_name)
    return (
        state is not None
        and state["failures"] >= CIRCUIT_FAILURE_THRESHOLD
        and not _circuit_open(tier_name, probe=False)
    )


def _release_probe(tier_name: str) -> None:
    """Give back a claimed probe whose call said nothing about the tier.

    A lost race, a cancelled request, a busy bridge and a non-answer record
    neither success nor failure; without this the slot stays taken for a
    whole cooldown and a recovered tier is skipped. After a recorded result
    there is no slot left, so calling it then changes nothing.
    """
    if state := _circuit_state.get(tier_name):
        state.pop("probe_at", None)


def _record_failure(tier_name: str) -> None:
    state = _circuit_state.setdefault(tier_name, {"failures": 0, "last_failure": 0})
    state["failures"] += 1
    state["last_failure"] = time.monotonic()
    state.pop("probe_at", None)


def _record_success(tier_name: str) -> None:
    _circuit_state.pop(tier_name, None)
    _tier_failure_reason.pop(tier_name, None)


def _record_rate_limit(tier_name: str, reset_seconds: int | None = None) -> None:
    """Trip circuit breaker immediately — a 429 is an explicit 'stop calling'.

    It stays open until the reset, when one is known.
    """
    if reset_seconds is None:
        preferred = any(
            t["name"] == tier_name and t.get("preferred") for t in CONFIG["tiers"]
        )
        reset_seconds = PREFERRED_LIMIT_CLOSED if preferred else 0
    now = time.monotonic()
    _circuit_state[tier_name] = {
        "failures": CIRCUIT_FAILURE_THRESHOLD,
        "last_failure": now,
        "open_until": now + min(reset_seconds, RATE_LIMIT_MAX_CLOSED),
    }


# ─── Balance Guard (protect $10 free-tier threshold) ─────────────

OPENROUTER_BALANCE_FLOOR = float(os.getenv("OPENROUTER_BALANCE_FLOOR", "10.0"))

_balance_cache: dict[str, float | None] = {"remaining": None, "checked_at": None}
_BALANCE_CHECK_INTERVAL = 300  # re-check at most every 5 minutes
_BALANCE_FAILURE_BACKOFF = 60  # after a failed lookup, wait this long to retry
_BALANCE_CHECK_TIMEOUT = 10  # seconds for the /credits lookup
# While lookups fail, the last good balance counts as known for this long.
_BALANCE_MAX_AGE = 3600
# Outcome of the most recent lookup, for describe_balance(): monotonic time of
# the last success, and the last failure reason (cleared on success).
_balance_status: dict[str, Any] = {"ok_at": None, "error": None}


def describe_balance() -> str:
    """Human-readable OpenRouter balance for status lines and alerts.

    Never renders an unknown balance as a number: a failing credits lookup
    says so, and a cached value served after a failure carries its age.
    """
    if not os.getenv("OPENROUTER_API_KEY", ""):
        return "not configured"
    remaining = _balance_cache.get("remaining")
    error = _balance_status.get("error")
    if remaining is None:
        if error:
            return f"unknown (lookup failed: {error})"
        return "unknown (not checked yet)"
    amount = f"${remaining:.2f}"
    if not error:
        return amount
    ok_at = _balance_status.get("ok_at")
    age = (
        "age unknown"
        if ok_at is None
        else f"{int((time.monotonic() - ok_at) // 60)} min old"
    )
    return f"{amount} ({age}; lookup failing: {error})"


def _known_balance() -> float | None:
    """The cached balance, or None once lookups have failed for too long."""
    ok_at = _balance_status.get("ok_at")
    if (
        _balance_status.get("error")
        and ok_at is not None
        and time.monotonic() - ok_at > _BALANCE_MAX_AGE
    ):
        return None
    return _balance_cache.get("remaining")


async def _check_openrouter_balance() -> float | None:
    """Return remaining OpenRouter balance from the credits API, or None.

    GET /api/v1/credits reports {total_credits, total_usage}; the remaining
    balance is the difference, read straight from the API so it stays true
    after deposits and top-ups (no locally-configured constant to drift).
    Cached for _BALANCE_CHECK_INTERVAL; on failure falls back to the last
    known value, for at most _BALANCE_MAX_AGE. None (unknown) holds paid chat
    and paid search and raises the alert; the free tiers go on.
    """
    now = time.monotonic()
    checked_at = _balance_cache.get("checked_at")
    # None means "never checked": due now, even on a host whose monotonic
    # clock is younger than the interval.
    if checked_at is not None and now - checked_at < _BALANCE_CHECK_INTERVAL:
        return _known_balance()

    api_key = os.getenv("OPENROUTER_API_KEY", "")
    if not api_key:
        return _known_balance()

    try:
        async with httpx.AsyncClient(timeout=_BALANCE_CHECK_TIMEOUT) as client:
            resp = await client.get(
                "https://openrouter.ai/api/v1/credits",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            if resp.status_code == 200:
                data = resp.json().get("data", {})
                remaining = float(data["total_credits"]) - float(data["total_usage"])
                _balance_cache["remaining"] = remaining
                _balance_cache["checked_at"] = now
                _balance_status["ok_at"] = now
                _balance_status["error"] = None
                return remaining
            logger.warning("openrouter credits lookup: HTTP %s", resp.status_code)
            _balance_status["error"] = f"HTTP {resp.status_code}"
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        logger.warning("openrouter credits lookup failed: %s", describe(exc))
        _balance_status["error"] = f"{type(exc).__name__}: {str(exc)[:80]}"

    # Back off instead of re-hitting a failing API on every request: stamp
    # the check so the next attempt comes _BALANCE_FAILURE_BACKOFF from now.
    _balance_cache["checked_at"] = (
        now - _BALANCE_CHECK_INTERVAL + _BALANCE_FAILURE_BACKOFF
    )
    return _known_balance()


# ─── Notification Debouncing ──────────────────────────────────────

_notification_last_sent: dict[str, float] = {}
_NOTIFICATION_DEBOUNCE_SECONDS = 120


def _alert_due(tier_name: str) -> bool:
    """Return True if enough time has passed since last notification for this tier."""
    now = time.monotonic()
    last = _notification_last_sent.get(tier_name)
    if last is not None and now - last < _NOTIFICATION_DEBOUNCE_SECONDS:
        return False
    _notification_last_sent[tier_name] = now
    return True


def _log_tier_event(tier_name: str, message: str) -> None:
    """Log a tier event (rate limit, error, switch). Never sends to Telegram.

    Telegram notifications go to the user's conversation chat and look like
    garbled bot responses, so these are log lines only, and every event is
    logged (no debounce: a dropped line hides the failure being debugged).
    Explicit admin alerts (balance guard) use telegram.notify() directly.
    """
    logger.warning("[tier] %s: %s", tier_name, message)


async def _balance_guard_alert(remaining: float) -> None:
    """Tell the operator OpenRouter is out of credit (debounced)."""
    if not _alert_due("balance-guard"):
        return
    with telegram.alert_source("balance-guard"):
        await telegram.notify(
            f"*Balance guard* — OpenRouter balance ${remaining:.2f}.\n"
            "Routing around OpenRouter until it's topped up."
        )


# ─── Timeouts ────────────────────────────────────────────────────

PROVIDER_TIMEOUT = 45  # per-provider attempt timeout on the chat path (seconds)
# Total ceiling for _llm_call across ALL tiers (seconds). The interactive chat
# path races tiers concurrently under REQUEST_DEADLINE, but the heartbeat path
# (_handle_heartbeat -> _llm_work_task/_llm_suggest_task -> _llm_call) still
# tries tiers sequentially. Without an aggregate cap a hung provider compounds
# to PROVIDER_TIMEOUT * len(tiers), blocking the heartbeat past the upstream
# OpenClaw client timeout and surfacing "LLM request timed out" to Telegram.
LLM_CALL_DEADLINE = 45
# One background attempt. Kept well below LLM_CALL_DEADLINE so a hung first
# tier times out (and counts against its breaker) with time left to try the
# next free tier.
BACKGROUND_ATTEMPT_TIMEOUT = 20
# Breaker key for the background web-search tier (CONFIG["search"]).
SEARCH_TIER = "search"
# Breaker key for site-limited searches (search_citations) on the same
# tier: a fault in the search plugin opens this one, not the research
# channel's.
SITE_SEARCH_TIER = "site-search"
# Breaker key for research's site-limited searches: run on demand with no
# interval guard, so their failures must not hold the hot pulse's.
RESEARCH_SEARCH_TIER = "research-site-search"


# ─── Failure Notes ───────────────────────────────────────────────

# Why each tier last failed (kept until it succeeds), so a skip behind an
# open breaker can still say what tripped it.
_tier_failure_reason: dict[str, str] = {}
# Why each tier did not answer in the current task's latest background call;
# empty after one that answered. A task's own record, so calls running in
# parallel cannot erase or mix each other's reasons.
_call_failures: ContextVar[dict[str, str] | None] = ContextVar(
    "call_failures", default=None
)
# The same record of the call that finished last, whichever task made it:
# what a caller sees that made no background call itself.
_last_call_failures: dict[str, str] = {}


def _failures() -> dict[str, str]:
    """The record this task's caller reads: its own, else the last one."""
    own = _call_failures.get()
    return _last_call_failures if own is None else own


def _note_failure(tier_name: str, reason: str) -> None:
    _tier_failure_reason[tier_name] = reason
    _failures()[tier_name] = reason


def _fail(tier_name: str, reason: str) -> None:
    """A background attempt failed: count it against the breaker, keep why."""
    _record_failure(tier_name)
    _note_failure(tier_name, reason)


def _breaker_open_reason(tier_name: str) -> str:
    """A tier skipped behind its open breaker still says what tripped it."""
    cause = _tier_failure_reason.get(tier_name)
    return f"{cause} (breaker open)" if cause else "breaker open"


def describe_last_failure() -> str:
    """'tier: cause; ...' for this task's last background call, if unanswered."""
    return _failure_summary(_failures())


def tier_failure(tier_name: str) -> str:
    """Why this tier's last call got no answer, or '' after one that did."""
    return _failures().get(tier_name, "")


# ─── Provider Call ───────────────────────────────────────────────

# One source of truth: the provider URLs come from models.json (a missing
# base_url is reported by _validate_config at import).
PROVIDER_URLS = {name: p.get("base_url", "") for name, p in CONFIG["providers"].items()}


async def _call_provider(
    provider: str,
    models: list[str],
    body: dict,
    api_key: str,
    deadline: float | None = None,
) -> httpx.Response:
    """Call a provider with the given body. Returns the raw response.

    ``deadline`` is how long the caller will wait. The claude-sub bridge is
    told it, so it answers or fails with its own reason before the caller
    gives up, instead of being cut off mid-session.
    """
    url = PROVIDER_URLS[provider]
    payload = {**body, "model": models[0]}
    if provider == "openrouter" and len(models) > 1:
        payload["models"] = models
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if provider == "claude-sub" and deadline is not None:
        headers["X-Deadline-Seconds"] = f"{deadline:g}"

    async with httpx.AsyncClient(timeout=PROVIDER_TIMEOUT) as client:
        return await client.post(url, headers=headers, json=payload)


# ─── Tier Routing Hints ────────────────────────────────────────────

TIER_HINTS = {
    "sub": "claude-sub",
    "subscription": "claude-sub",
    "paid": "openrouter-paid",
    "claude": "openrouter-paid",
}

_validate_config(CONFIG, TIER_HINTS)


# ─── Synthetic Response Helper ────────────────────────────────────


def _synthetic_response(text: str) -> JSONResponse:
    """Return a synthetic OpenAI-compatible chat response (no LLM call)."""
    return JSONResponse(
        content={
            "id": "clawrange-synthetic",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
        }
    )


# ─── /tier Command ───────────────────────────────────────────────


def tier_snapshot() -> list[dict[str, str]]:
    """Read-only status of every tier: TRIPPED, ACTIVE (last used) or ready.

    Never claims the half-open probe (probe=False): status displays are
    polled, and claiming the probe there kept a tripped tier from ever
    getting the real request that would close its breaker.
    """
    out = []
    for tier in CONFIG["tiers"]:
        name = tier["name"]
        if _circuit_open(name, probe=False):
            marker = "TRIPPED"
        elif name == _last_tier_used:
            marker = "ACTIVE"
        else:
            marker = "ready"
        out.append({"name": name, "status": marker, "description": tier["description"]})
    return out


async def tier_status_text() -> str:
    """The tiers, the balance and the last tier used, for /tier and Telegram."""
    await _check_openrouter_balance()  # refresh the cache (rate-limited inside)
    lines = ["Tier Status\n"]
    for t in tier_snapshot():
        lines.append(f"  [{t['status']}] {t['name']} — {t['description']}")
    lines += [
        "",
        f"OpenRouter balance: {describe_balance()} "
        f"(floor: ${OPENROUTER_BALANCE_FLOOR:.2f})",
        f"Last used: {_last_tier_used or 'none yet'}",
        "Paid tier: only when you add !paid at the end of a message",
    ]
    return "\n".join(lines)


async def _llm_call(
    prompt: str, max_tokens: int = 100, web_search: bool = False
) -> str | None:
    """Send a focused prompt to the first available LLM tier.

    Returns the response text, or None on failure. Used for both
    task suggestions (thinking) and task execution (working).

    When web_search=True, routes through CONFIG["search"] — a dedicated
    tier (OpenRouter `:online`) that performs server-side web search.
    The claude-sub bridge runs with no tools, so it cannot search.
    """
    failures: dict[str, str] = {}
    _call_failures.set(failures)
    try:
        if web_search:
            text = await _llm_call_search(prompt, max_tokens)
        else:
            text = await _llm_call_tiers(prompt, max_tokens)
        if text:
            failures.clear()
        return text
    finally:
        _last_call_failures.clear()
        _last_call_failures.update(failures)


async def _tier_block(tier: dict) -> str | None:
    """Why no call to this tier can work now, chat or background: no URL, no
    key or no credit. None when nothing stands in the way."""
    provider = tier["provider"]
    if provider not in PROVIDER_URLS:
        return f"provider {provider!r} has no URL configured"
    env_key = CONFIG["providers"][provider]["env_key"]
    if not os.getenv(env_key, ""):
        return f"{env_key} not set"
    if provider == "openrouter":
        remaining = await _check_openrouter_balance()
        # A zero or negative balance blocks every OpenRouter model, the free
        # ones included, with 402 errors: do not wait for them.
        if remaining is not None and remaining <= 0:
            return f"out of credit (balance {describe_balance()})"
    return None


async def _paid_hold(tier: dict) -> str | None:
    """Why the balance floor holds this paid tier, or None. An unknown balance
    holds it: the floor exists to protect credit we cannot see."""
    if tier["provider"] != "openrouter":
        return None
    remaining = await _check_openrouter_balance()
    if remaining is not None and remaining > OPENROUTER_BALANCE_FLOOR:
        return None
    state = "cannot be confirmed as" if remaining is None else "is not"
    return (
        f"OpenRouter balance {describe_balance()} {state} above "
        f"the ${OPENROUTER_BALANCE_FLOOR:.2f} paid floor"
    )


async def _usable_in_background(tier: dict) -> bool:
    """Whether a background call may try this tier at all; notes why not.

    The gates that do not depend on the breaker or the time left.
    """
    # The paid chat tier is never tried here: it is opt-in per chat
    # message (!paid / !claude). web_search=True does spend paid
    # :online credit, behind the floor in _llm_call_search.
    if tier.get("paid"):
        _failures()[tier["name"]] = "not tried (paid is opt-in)"
        return False
    if block := await _tier_block(tier):
        logger.info("background LLM: skip %s: %s", tier["name"], block)
        _failures()[tier["name"]] = block
        return False
    return True


async def _llm_call_tiers(prompt: str, max_tokens: int) -> str | None:
    """Try the free tiers one at a time, preferred first, under one deadline."""
    # The tier being tried, so the overall deadline can charge it.
    inflight: list[str] = []

    async def _try_tiers() -> str | None:
        deadline_at = time.monotonic() + LLM_CALL_DEADLINE
        for tier in _preferred_first(CONFIG["tiers"]):
            tier_name = tier["name"]
            if not await _usable_in_background(tier):
                continue
            # If the overall deadline fires first instead, the handler below
            # charges the in-flight tier, so a hang always reaches the breaker.
            budget = min(BACKGROUND_ATTEMPT_TIMEOUT, deadline_at - time.monotonic())
            if budget <= 0:
                logger.warning("background LLM: deadline reached before %s", tier_name)
                return None
            # Last gate, so a claimed half-open probe is always really used.
            if _circuit_open(tier_name):
                logger.info("background LLM: skip %s: breaker open", tier_name)
                _failures()[tier_name] = _breaker_open_reason(tier_name)
                continue
            inflight[:] = [tier_name]
            body = _prompt_body(prompt, max_tokens)
            resp = await _send_background(
                tier_name, tier["provider"], tier["models"], body, budget
            )
            inflight.clear()
            if resp is not None and (text := _reply_text(tier_name, resp)):
                return text
        return None

    # Cap total time so a hung provider can't compound across tiers and block
    # the heartbeat past the upstream client timeout. On timeout, return None —
    # callers (_llm_work_task / _llm_suggest_task) degrade gracefully.
    try:
        return await asyncio.wait_for(_try_tiers(), timeout=LLM_CALL_DEADLINE)
    except TimeoutError:
        logger.warning(
            "background LLM: exceeded %ss deadline across tiers (in flight: %s)",
            LLM_CALL_DEADLINE,
            inflight or "none",
        )
        for tier_name in inflight:
            _fail(tier_name, f"no reply within the {LLM_CALL_DEADLINE}s deadline")
        return None


def _prompt_body(prompt: str, max_tokens: int, **extra: Any) -> dict:
    """Chat body for a single-prompt background call. ``extra`` are OpenRouter's
    own fields (``reasoning``, ``plugins``); one that is None is left out."""
    return {
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.7,
        **{key: value for key, value in extra.items() if value is not None},
    }


async def _send_background(
    tier_name: str, provider: str, models: list[str], body: dict, timeout: float
) -> httpx.Response | None:
    """One background provider call: its 200, or None after logging why (tier,
    HTTP status and the first 200 chars of the body).

    Every failure counts against the tier's breaker; a timeout is one too.
    What a 200 is worth is for `_reply_text` or `_cited_pages` to say.
    """
    api_key = os.getenv(CONFIG["providers"][provider]["env_key"], "")
    try:
        resp = await asyncio.wait_for(
            _call_provider(provider, models, body, api_key, deadline=timeout),
            timeout=timeout,
        )
    except TimeoutError:
        logger.warning("background LLM: %s: no reply within %.0fs", tier_name, timeout)
        _fail(tier_name, f"no reply within {timeout:.0f}s")
        return None
    except asyncio.CancelledError:
        _release_probe(tier_name)
        raise
    except Exception as exc:
        logger.warning("background LLM: %s: %s: %s", tier_name, type(exc).__name__, exc)
        _fail(tier_name, f"connection failed ({type(exc).__name__})")
        return None

    if resp.status_code != 200:
        _note_bad_status(tier_name, resp)
        return None
    return resp


def _note_bad_status(tier_name: str, resp: httpx.Response) -> None:
    """Any status but 200: a one-off skip, or a failure on the breaker."""
    _note_failure(tier_name, provider_errors._classify_failure(resp))
    if provider_errors._skip_reason(resp):
        logger.warning("background LLM: %s: %s", tier_name, resp.text[:200])
        _release_probe(tier_name)
        return
    if provider_errors._is_rate_limited(resp):
        _record_rate_limit(tier_name, provider_errors._get_reset_seconds(resp))
    else:
        _record_failure(tier_name)
    logger.warning(
        "background LLM: %s: HTTP %s: %s",
        tier_name,
        resp.status_code,
        resp.text[:200],
    )


# What reading a reply of the wrong shape raises.
_MALFORMED = (ValueError, LookupError, TypeError, AttributeError)


def _fail_malformed(tier_name: str, resp: httpx.Response, exc: Exception) -> None:
    logger.warning(
        "background LLM: %s: malformed reply (%s): %s",
        tier_name,
        type(exc).__name__,
        resp.text[:200],
    )
    _fail(tier_name, "malformed reply")


def _reply_text(
    tier_name: str, resp: httpx.Response, citations: bool = False
) -> str | None:
    """The text of a 200, with its source links when ``citations``, or None
    when it is no usable reply. Either way the breaker is told."""
    try:
        choice = resp.json()["choices"][0]
        msg = choice["message"]
        finish = choice.get("finish_reason") or ""
        text = (msg.get("content") or "").strip()
        if citations:
            refs = _extract_openrouter_citations(msg.get("annotations") or [])
            if refs:
                text = f"{text}\n\n{refs}" if text else refs
    except _MALFORMED as exc:
        _fail_malformed(tier_name, resp, exc)
        return None
    if not text:
        logger.warning(
            "background LLM: %s: empty reply: %s", tier_name, resp.text[:200]
        )
        # A reasoning model can spend all of max_tokens before it answers.
        cause = "empty reply"
        if finish == "length":
            cause += " (max_tokens spent before any answer)"
        _fail(tier_name, cause)
        return None
    _record_success(tier_name)
    return text


def _cited_pages(tier_name: str, resp: httpx.Response) -> list[dict] | None:
    """Each `url_citation` of a 200, or None when it cited no page; its text
    does not matter. Either way the breaker is told."""
    try:
        pages = [
            a["url_citation"]
            for a in resp.json()["choices"][0]["message"].get("annotations") or []
            if a.get("type") == "url_citation" and a.get("url_citation")
        ]
    except _MALFORMED as exc:
        _fail_malformed(tier_name, resp, exc)
        return None
    if not pages:
        logger.warning(
            "background LLM: %s: reply cited no pages: %s", tier_name, resp.text[:200]
        )
        _fail(tier_name, "reply cited no pages")
        return None
    _record_success(tier_name)
    return pages


async def search_allowed() -> bool:
    """False when the balance floor holds the paid search tier.

    The search tier is denied while the OpenRouter balance is unknown or at
    or below OPENROUTER_BALANCE_FLOOR. Callers use this to tell that denial
    from an outage: a denied search is policy, not a provider failure. A
    missing search config or key is not the floor, so it reports allowed.
    """
    search_cfg = CONFIG.get("search")
    if not search_cfg or search_cfg["provider"] != "openrouter":
        return True
    if not os.getenv(CONFIG["providers"]["openrouter"]["env_key"], ""):
        return True
    remaining = await _check_openrouter_balance()
    return remaining is not None and remaining > OPENROUTER_BALANCE_FLOOR


async def _search_budget(tier_name: str = SEARCH_TIER) -> float | None:
    """Seconds left for one search-tier attempt, or None when a gate holds.

    The gates: the search tier is configured, its key is set, the balance
    floor allows paid search (an unknown balance denies) and the breaker
    `tier_name` is closed. Each refusal is noted under `tier_name` for
    describe_last_failure().
    """
    search_cfg = CONFIG.get("search")
    if not search_cfg:
        _failures()[tier_name] = "no search tier configured"
        return None

    # The balance lookup and the attempt share one LLM_CALL_DEADLINE.
    deadline_at = time.monotonic() + LLM_CALL_DEADLINE
    env_key = CONFIG["providers"][search_cfg["provider"]]["env_key"]
    if not os.getenv(env_key, ""):
        logger.info("background search: skip: %s is not set", env_key)
        _failures()[tier_name] = f"{env_key} not set"
        return None
    if not await search_allowed():
        logger.warning(
            "background search: skip: OpenRouter balance %s (floor $%.2f)",
            describe_balance(),
            OPENROUTER_BALANCE_FLOOR,
        )
        _failures()[tier_name] = (
            f"held by the balance floor (balance {describe_balance()})"
        )
        return None
    budget = deadline_at - time.monotonic()
    if budget <= 0:
        logger.warning("background search: deadline reached before the attempt")
        _failures()[tier_name] = "deadline reached before the attempt"
        return None
    if _circuit_open(tier_name):
        logger.info("background search: skip: %s breaker open", tier_name)
        _failures()[tier_name] = _breaker_open_reason(tier_name)
        return None
    return budget


async def _llm_call_search(prompt: str, max_tokens: int) -> str | None:
    """Route web-search tasks to the dedicated search tier (OpenRouter :online).

    The model name carries the `:online` suffix, which tells OpenRouter to run
    Exa-powered web search before generation and attach url_citation
    annotations to the response. We extract those citations and append them
    to the answer text so Telegram messages include real source links.

    `:online` models are paid, so this obeys the same balance floor as
    !paid (an unknown balance denies) and has its own breaker (SEARCH_TIER).
    """
    budget = await _search_budget()
    if budget is None:
        return None
    search_cfg = CONFIG["search"]
    body = _prompt_body(prompt, max_tokens, reasoning=search_cfg.get("reasoning"))
    resp = await _send_background(
        SEARCH_TIER, search_cfg["provider"], search_cfg["models"], body, budget
    )
    return None if resp is None else _reply_text(SEARCH_TIER, resp, citations=True)


# The search engine for site-limited searches. Exa returns no Reddit
# pages and Anthropic's native search refuses reddit.com (probed
# 2026-12-13); Parallel takes path filters such as reddit.com/r/<sub>.
SITE_SEARCH_ENGINE = "parallel"
# Results per site-limited search; each one is billed.
MAX_SITE_RESULTS = 20


async def search_citations(
    query: str,
    include_domains: list[str],
    max_results: int = 10,
    *,
    tier_name: str = SITE_SEARCH_TIER,
) -> list[dict] | None:
    """Pages a web search finds for `query`, limited to `include_domains`.

    Runs on the search tier with its gates and breaker. Returns the
    `url_citation` dicts (`url`, `title`, `content`) the search attached,
    or None when the tier could not run, failed or cited no page
    (tier_failure(tier_name) says why). The model is told to answer
    in one word: the citations are the result, and a short reply keeps a
    call near the search price. `max_results` is held to 1-20.
    `tier_name` is the breaker and failure key: SITE_SEARCH_TIER for the
    pulse, RESEARCH_SEARCH_TIER for research.
    """
    failures: dict[str, str] = {}
    _call_failures.set(failures)
    try:
        return await _site_search(query, include_domains, max_results, tier_name)
    finally:
        _last_call_failures.pop(tier_name, None)
        _last_call_failures.update(failures)


async def _site_search(
    query: str, include_domains: list[str], max_results: int, tier_name: str
) -> list[dict] | None:
    """The gates, the call and the citation filter of search_citations."""
    budget = await _search_budget(tier_name)
    if budget is None:
        return None
    search_cfg = CONFIG["search"]
    body = _prompt_body(
        f"{query}\n\nReply with OK.",
        20,
        reasoning=search_cfg.get("reasoning"),
        plugins=[
            {
                "id": "web",
                "engine": SITE_SEARCH_ENGINE,
                "max_results": max(1, min(max_results, MAX_SITE_RESULTS)),
                "include_domains": include_domains,
            }
        ],
    )
    resp = await _send_background(
        tier_name, search_cfg["provider"], search_cfg["models"], body, budget
    )
    pages = None if resp is None else _cited_pages(tier_name, resp)
    if pages is None:
        return None
    return [
        c
        for c in pages
        if c.get("url") and not _is_persona_citation(c["url"], c.get("title", ""))
    ]


def _blocked_citation_patterns() -> list[re.Pattern[str]]:
    """Compiled `assistant.search_hygiene.blocked_citations` regexes."""
    patterns = tenant_profile.search_hygiene().get("blocked_citations") or []
    return [re.compile(p, re.IGNORECASE) for p in patterns]


def _is_persona_citation(url: str, title: str) -> bool:
    """Return True when a citation URL/title matches the persona's blocked
    citation patterns (e.g. lore pages for a fictional persona).

    Belt-and-suspenders for _strip_persona_backstory: even if a soul.md
    edit leaks persona names past the stripper, matching search results
    never reach the operator's message.
    """
    haystack = f"{url} {title}"
    return any(p.search(haystack) for p in _blocked_citation_patterns())


def _extract_openrouter_citations(annotations: list[dict]) -> str:
    """Pull URLs and titles from OpenRouter `:online` url_citation annotations.

    OpenRouter's `:online` plugin returns citations on the message via:
        message.annotations[].type == "url_citation"
        message.annotations[].url_citation = {url, title, content, "
        start_index, end_index}

    Citations matching the persona's blocked patterns are filtered out —
    see _is_persona_citation.
    """
    refs: list[str] = []
    idx = 0
    for ann in annotations:
        if ann.get("type") != "url_citation":
            continue
        c = ann.get("url_citation", {})
        url = c.get("url", "")
        title = c.get("title", "")
        if not url:
            continue
        if _is_persona_citation(url, title):
            continue
        idx += 1
        snippet = (c.get("content") or "")[:120]
        refs.append(f"{idx}. [{title}]({url})\n   {snippet}")
    return "\n".join(refs)


# ─── Tier Helpers ─────────────────────────────────────────────────


def _remember_tier(tier_name: str) -> None:
    """Log a tier switch and remember the tier that served this request."""
    global _last_tier_used
    if _last_tier_used is not None and _last_tier_used != tier_name:
        _log_tier_event(
            f"tier-change:{_last_tier_used}:{tier_name}",
            f"Tier switch: {_last_tier_used} to {tier_name}",
        )
    _last_tier_used = tier_name


# ─── Fire-and-forget tasks ───────────────────────────────────────

# asyncio keeps only weak references to tasks; an un-held fire-and-forget
# task can be garbage collected mid-flight. Hold them until they finish.
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _preferred_first(tiers: list[dict]) -> list[dict]:
    """Preferred tiers (the subscription) first, the rest in config order."""
    return sorted(tiers, key=lambda t: not t.get("preferred"))


def _failure_summary(failures: dict[str, str]) -> str:
    """``tier: reason; tier: reason`` for a failure line."""
    return "; ".join(f"{name}: {why}" for name, why in failures.items())
