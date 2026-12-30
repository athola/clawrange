"""Connector primitives and type contracts.

A connector is a declarative source -> transform -> sink chain wired in a
tenant profile. The code here owns the *kinds* (the reusable primitives);
the profile owns *which* kinds are wired and with what parameters. Sources
yield raw dict rows, transforms map/clean them, and sinks persist them via
the backend-agnostic ``CRMAdapter``.
"""

from __future__ import annotations

import re
from typing import Any, Protocol

import httpx

from errors import describe, http_reason


class ConnectorNotConfigured(ValueError):
    """A connector's required setting is empty (usually an unset ``${VAR}``).

    Raised instead of returning ``[]`` so an unconfigured sync records an
    error rather than "ok (0 written)". The message names the setting,
    never its value.
    """


class NothingKept(ValueError):
    """Rows were fetched but none of them could be stored: the transform kept
    none, or none has the sink's upsert key.

    Usually a renamed column, a misspelled mapping or an unreadable date
    format, so it is an error rather than "ok (0 written)". The message holds
    counts and field names only, no row data.
    """


class ConnectorBusy(RuntimeError):
    """This connector is already syncing."""


def failure_text(exc: Exception) -> str:
    """What went wrong, for a log or a stored status, without a credential.

    An httpx message can hold the full URL, whose query may carry a key, or a
    header value it could not send.
    """
    if isinstance(exc, httpx.HTTPError | httpx.InvalidURL):
        return http_reason(exc)
    return re.sub(r"\w+://\S+", "<url>", describe(exc))


# A row at any stage of the pipeline. Sources emit raw rows (source-column
# keys); transforms emit CRM-field rows; sinks consume those.
Record = dict[str, Any]


class Source(Protocol):
    """Fetch raw rows. ``client`` is injectable for tests (httpx)."""

    def __call__(self, spec: dict, *, client: Any | None = None) -> list[Record]: ...


class Transform(Protocol):
    """Map/clean rows according to ``spec``."""

    def __call__(self, rows: list[Record], spec: dict) -> list[Record]: ...


class Sink(Protocol):
    """Persist records via a CRM adapter; return the count written (an
    ``UpsertCount`` when the adapter can tell its parts)."""

    def __call__(self, records: list[Record], spec: dict, crm: Any) -> int: ...
