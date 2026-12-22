"""Shared exception types and how to name a failure.

An upstream failure (a scanner API, the LLM tiers, a web fetch) must not
look like an empty result: callers that cannot tell "nothing found" from
"could not look" report failures as success. Raise ``UpstreamError`` for
the latter and let the caller decide how to surface it.
"""

import httpx


class UpstreamError(RuntimeError):
    """An external dependency failed, so no result is available."""


def describe(exc: BaseException) -> str:
    """``Type: message``, or just the type when there is no message.

    httpx connect and timeout errors often carry no text, so logging the bare
    exception says nothing about what broke. The message is kept as it is and
    may hold a URL: use ``http_reason`` where that must not show.
    """
    message = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def http_reason(exc: Exception) -> str:
    """A short description of a fetch failure that never holds a URL."""
    if isinstance(exc, httpx.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.ConnectError):
        cause = str(exc).lower()
        if "certificate" in cause or "ssl" in cause or "tls" in cause:
            return "TLS verification failed"
        return "connection failed"
    if isinstance(exc, ValueError):
        return "response was not valid JSON"
    return f"request failed ({type(exc).__name__})"
