"""What a provider's error reply means: rate limit, reset time, cause.

Pure functions over an httpx response; no state and no I/O. Imports nothing
from the service.
"""

import re
from datetime import UTC, datetime, timedelta

import httpx

# ─── Rate Limit Detection ─────────────────────────────────────────

_RATE_LIMIT_KEYWORDS = ("rate limit", "rate_limit", "ratelimit", "too many requests")


def _is_rate_limited(resp: httpx.Response) -> bool:
    """Detect rate limiting from status code or response body keywords."""
    if resp.status_code == 429:
        return True
    if resp.status_code in (400, 403):
        try:
            body = resp.json()
            error = body.get("error", {})
            msg = error.get("message", "") if isinstance(error, dict) else str(error)
            return any(kw in msg.lower() for kw in _RATE_LIMIT_KEYWORDS)
        except Exception:
            pass
    return False


# Out of credit, as each provider says it: OpenRouter 402 "Insufficient
# credits", OpenAI-style insufficient_quota. Retrying cannot fix these, so
# naming them sends the operator to top up rather than wait.
_NO_CREDIT_KEYWORDS = (
    "insufficient credit",
    "insufficient balance",
    "insufficient_quota",
    "insufficient quota",
    "out of credit",
)


# The claude-sub bridge's error.code values (scripts/claude_bridge.py).
# A busy queue or a model reply the bridge could not parse says nothing
# about the tier's health, so those skip the tier without a breaker hit.
_BRIDGE_SKIP = {"busy": "bridge busy", "bad_reply": "bad reply"}
_BRIDGE_REASONS = {
    **_BRIDGE_SKIP,
    "login_expired": "login expired: run claude, then /login",
    "timeout": "no reply in time",
}


def _error_code(resp: httpx.Response) -> str:
    try:
        error = resp.json().get("error", {})
    except Exception:
        return ""
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else ""


# The request does not fit the model: another tier may take it, and this one
# is healthy.
TOO_LONG = "conversation too long"
_TOO_LONG_RE = re.compile(r"context[ _-]?(?:length|window)|prompt is too long", re.I)


def _skip_reason(resp: httpx.Response) -> str | None:
    """Reason to skip this tier once without counting a failure, if any."""
    if resp.status_code in (400, 413) and _TOO_LONG_RE.search(resp.text):
        return TOO_LONG
    return _BRIDGE_SKIP.get(_error_code(resp))


def _classify_failure(resp: httpx.Response) -> str:
    """Short operator-facing cause for a non-200 provider reply."""
    if reason := _skip_reason(resp) or _BRIDGE_REASONS.get(_error_code(resp)):
        return reason
    msg = ""
    try:
        error = resp.json().get("error", {})
        if isinstance(error, dict):
            msg = str(error.get("message", ""))
        else:
            msg = str(error)
    except Exception:
        msg = resp.text[:200]
    lowered = msg.lower()
    if resp.status_code == 402 or any(kw in lowered for kw in _NO_CREDIT_KEYWORDS):
        return "out of credit"
    if _is_rate_limited(resp):
        return "rate-limited"
    if resp.status_code in (401, 403):
        return "API key rejected"
    return f"HTTP {resp.status_code}"


_RESET_HEADERS = ("x-ratelimit-reset-requests", "x-ratelimit-reset", "ratelimit-reset")

# Patterns to extract timing from OpenRouter error messages. Six digits at
# most: a longer number is no wait time, and would overflow the date math.
_RESET_SECONDS_RE = re.compile(r"(?<!\d)(\d{1,6})\s*(?:second|sec|s\b)", re.IGNORECASE)
_RESET_MINUTES_RE = re.compile(r"(?<!\d)(\d{1,6})\s*(?:minute|min|m\b)", re.IGNORECASE)
_RESET_HOURS_RE = re.compile(r"(?<!\d)(\d{1,6})\s*(?:hour|hr|h\b)", re.IGNORECASE)


def _reset_number_at(value: float) -> datetime | None:
    """When a numeric reset header means, UTC; None if it makes no sense.

    Providers send seconds from now, epoch seconds or epoch milliseconds
    (OpenRouter), told apart by size: 1e9 seconds is 31 years as a wait and
    2001 as a date, and 1e11 is the year 5138 as a date.
    """
    if not 0 <= value < 1e14:  # also false for nan
        return None
    if value < 1e9:
        return datetime.now(UTC) + timedelta(seconds=value)
    return datetime.fromtimestamp(value / 1000 if value >= 1e11 else value, tz=UTC)


def _header_reset_at(resp: httpx.Response) -> datetime | None:
    """First usable reset time in the rate-limit headers, UTC."""
    for header in _RESET_HEADERS:
        value = resp.headers.get(header)
        if not value:
            continue
        try:
            number = float(value)
        except ValueError:
            pass
        else:
            if at := _reset_number_at(number):
                return at
            continue
        try:
            at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        return at if at.tzinfo else at.replace(tzinfo=UTC)
    return None


def _error_meta(resp: httpx.Response) -> tuple[dict, str]:
    """(error.metadata, error.message) from an error body; empty when absent."""
    try:
        body = resp.json()
    except Exception:
        return {}, ""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return {}, ""
    meta = error.get("metadata")
    meta = dict(meta) if isinstance(meta, dict) else {}
    if not isinstance(meta.get("raw"), str):
        meta.pop("raw", None)  # read as text below
    return meta, str(error.get("message") or "")


def _message_reset(msg: str) -> tuple[int, str] | None:
    """(seconds, human text) for the reset timing named in an error message."""
    if m := _RESET_HOURS_RE.search(msg):
        h = int(m.group(1))
        at = datetime.now(UTC) + timedelta(hours=h)
        return h * 3600, f"at ~{at.strftime('%H:%M UTC')} (~{h}h)"
    if m := _RESET_MINUTES_RE.search(msg):
        return int(m.group(1)) * 60, f"in ~{int(m.group(1))}min"
    if m := _RESET_SECONDS_RE.search(msg):
        return int(m.group(1)), f"in {int(m.group(1))}s"
    lower = msg.lower()
    if "day" in lower or "daily" in lower:
        return 86400, "daily limit — resets in up to 24h"
    if "upstream" in lower or "retry shortly" in lower:
        # Transient upstream throttle: no stated time, conservative estimate.
        return 20, "upstream provider throttled — retry in a few minutes"
    return None


def _get_reset_info(resp: httpx.Response) -> str:
    """Rate limit reset time as a human-readable string, '' if unknown.

    Checks retry-after (seconds), x-ratelimit-reset-* (epoch/ISO), body
    metadata, then error message text.
    """
    retry_after = resp.headers.get("retry-after")
    if retry_after and retry_after.isdigit():
        seconds = int(retry_after)
        return f"in {seconds}s" if seconds < 120 else f"in ~{seconds // 60}min"
    at = _header_reset_at(resp)
    if at is not None:
        delta = at - datetime.now(UTC)
        stamp = f"at {at.strftime('%H:%M UTC')}"
        return (
            f"{stamp} (~{int(delta.total_seconds()) // 60}min)"
            if delta > timedelta(0)
            else stamp
        )
    meta, message = _error_meta(resp)
    raw = meta.get("ratelimit_reset") or meta.get("retry_after")
    if raw:
        return f"at {raw}"
    # OpenRouter puts the provider error in metadata.raw.
    for text in (meta.get("raw", ""), message):
        if text and (found := _message_reset(text)):
            return found[1]
    return ""


def _get_reset_seconds(resp: httpx.Response) -> int | None:
    """Rate limit reset time in seconds, or None if unknown."""
    retry_after = resp.headers.get("retry-after")
    if retry_after and retry_after.isdigit():
        return max(int(retry_after), 1)
    at = _header_reset_at(resp)
    if at is not None:
        delta = at - datetime.now(UTC)
        if delta > timedelta(0):
            return max(int(delta.total_seconds()), 1)
    meta, message = _error_meta(resp)
    raw = meta.get("retry_after")
    if raw and str(raw).isdigit():
        return max(int(raw), 1)
    for text in (meta.get("raw", ""), message):
        if text and (found := _message_reset(text)):
            return found[0]
    return None


def _get_rate_limit_detail(resp: httpx.Response) -> str:
    """Provider name and reason from a rate limit response."""
    meta, _ = _error_meta(resp)
    provider, raw = meta.get("provider_name", ""), meta.get("raw", "")
    if provider and raw:
        return f"({provider}: {raw[:120]})"
    if provider:
        return f"(provider: {provider})"
    return f"({raw[:120]})" if raw else ""
