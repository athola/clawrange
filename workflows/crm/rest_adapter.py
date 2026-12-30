"""REST CRM adapter — a thin, documented stub that proves the seam.

Its job is to demonstrate that the pluggable ``CRMAdapter`` interface is
real: flip ``crm.adapter: rest`` in a profile and lead writes/reads go to
an HTTP CRM instead of the bundled SQLite one — no pipeline changes.

``upsert``/``list`` are implemented against a generic REST shape (an
``objects`` map of ``"<METHOD> /path"`` endpoints: ``create`` and ``list``
required for upsert, optional ``update`` with an ``{id}`` placeholder) and
are exercised in
tests via an injected httpx client. ``run_template`` deliberately raises:
SaaS CRMs do not run ad-hoc SQL, so analytics there means a server-side
report you map in — out of scope for this reference stub.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from errors import UpstreamError, http_reason
from http_auth import auth_headers

from .adapter import CRMAdapter, RecordList, UpsertCount

logger = logging.getLogger("clawrange.crm.rest")

TIMEOUT_S = 15.0  # per request to the remote CRM
# 4xx answers about the login, the path or the request rate: the next record
# would fail the same way, so they end the run.
_FAILS_FOR_ALL = {401, 403, 404, 405, 408, 429}


class RecordRejected(UpstreamError):
    """The CRM refused this request for what it holds, such as a bad email."""


def _has_more(resp: httpx.Response, data: Any, returned: int) -> bool:
    """Whether a list reply says that it left records out."""
    if resp.links.get("next"):
        return True
    if not isinstance(data, dict):
        return False
    nested = [data.get(k) for k in ("paging", "links", "_links", "meta")]
    blocks = [data, *(b for b in nested if isinstance(b, dict))]
    if any(b.get(k) for b in blocks for k in ("next", "next_page", "has_more")):
        return True
    # An empty page means the filter worked, whatever the total counts.
    totals = [b.get(k) for b in blocks for k in ("total", "total_count", "count")]
    return returned > 0 and any(isinstance(n, int) and n > returned for n in totals)


class RestCRM(CRMAdapter):
    def __init__(self, cfg: dict, client: httpx.Client | None = None):
        self.cfg = cfg or {}
        self.base_url = self.cfg.get("base_url", "")
        self.objects = self.cfg.get("objects", {}) or {}
        self._client = client

    def _headers(self) -> dict:
        return auth_headers(self.cfg.get("auth"))

    def _http(self) -> httpx.Client:
        # Built once and reused: a client per call leaked connection pools.
        if self._client is None:
            self._client = httpx.Client(
                base_url=self.base_url, headers=self._headers(), timeout=TIMEOUT_S
            )
        return self._client

    def _endpoint(self, object: str, action: str) -> tuple[str, str]:
        spec = (self.objects.get(object) or {}).get(action)
        if not spec:
            raise ValueError(f"no '{action}' endpoint configured for object '{object}'")
        method, path = spec.split(" ", 1)
        return method.upper(), path.strip()

    def init(self) -> None:
        if not self.base_url:
            logger.warning("RestCRM: no base_url configured (adapter unconfigured)")

    def _existing(self, object: str, upsert_key: str, value) -> dict | None:
        """The remote record whose ``upsert_key`` equals ``value``, if any.

        Asks the list endpoint with ``?<upsert_key>=<value>`` and confirms
        the match client-side, since a CRM may ignore unknown filters. When
        no returned record has that field, the shape is not one we can read,
        and "not found" would create a duplicate. The same goes for a reply
        that holds other records and says there are more.
        """
        rows, more = self._fetch(object, {upsert_key: value})
        if rows and not any(upsert_key in row for row in rows):
            raise UpstreamError(f"CRM records for '{object}' have no '{upsert_key}'")
        for row in rows:
            if str(row.get(upsert_key, "")).casefold() == (str(value).casefold()):
                return row
        if more:
            raise UpstreamError(
                f"CRM answered the '{upsert_key}' lookup for '{object}' in pages, "
                "so an existing record could be missed"
            )
        return None

    def _request(
        self, method: str, path: str | httpx.URL, **kwargs: Any
    ) -> httpx.Response:
        """One request; any failure is an UpstreamError without the URL."""
        try:
            resp = self._http().request(method, path, **kwargs)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            status = resp.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
            rejected = 400 <= status < 500 and status not in _FAILS_FOR_ALL
            kind = RecordRejected if rejected else UpstreamError
            raise kind(f"CRM request failed: {http_reason(exc)}") from None
        return resp

    def upsert(self, object: str, records: list[dict], upsert_key: str) -> int:
        """Create records whose ``upsert_key`` is new; update (with an
        ``update`` endpoint such as ``"PATCH /leads/{id}"``) or skip the
        rest, so a re-sync never duplicates remote leads. A record the CRM
        refuses is counted and the others still go; an outage ends the run."""
        method, path = self._endpoint(object, "create")
        try:
            self._endpoint(object, "list")
        except ValueError as exc:
            raise ValueError(
                f"RestCRM.upsert needs a 'list' endpoint for '{object}' to honor "
                f"upsert_key '{upsert_key}'"
            ) from exc
        new = changed = rejected = 0
        for number, rec in enumerate(records, 1):
            value = rec.get(upsert_key)
            if value in (None, ""):
                logger.warning("RestCRM.upsert: skipping record missing %s", upsert_key)
                continue
            existing = self._existing(object, upsert_key, value)
            try:
                if existing is None:
                    self._request(method, path, json=rec)
                    new += 1
                elif self._update(object, existing, rec, upsert_key):
                    changed += 1
            except RecordRejected as exc:
                rejected += 1
                logger.warning("RestCRM.upsert: record %d rejected: %s", number, exc)
        return UpsertCount(new, changed, rejected)

    def _update(self, object: str, existing: dict, rec: dict, upsert_key: str) -> bool:
        """Send ``rec`` to the record it matches; False when that has the same
        values already or no ``update`` endpoint is configured."""
        if not (self.objects.get(object) or {}).get("update"):
            return False
        method, path = self._endpoint(object, "update")
        rid = existing.get("id")
        if rid in (None, ""):
            raise UpstreamError(f"CRM record for '{object}' has no id")
        # The sync's own date, or its guess: not the remote record's.
        changes = {k: v for k, v in rec.items() if k != "created_at"}
        if all(existing.get(k) == v for k, v in changes.items() if k != upsert_key):
            return False
        self._request(method, path.format(id=rid), json=changes)
        return True

    def list(
        self, object: str, filters: dict | None = None, limit: int = 100
    ) -> list[dict]:
        return self.page(object, filters, limit)[0]

    def page(
        self, object: str, filters: dict | None = None, limit: int = 100
    ) -> tuple[RecordList, bool]:
        """One list reply, filtered again here: a CRM may ignore a filter it
        does not know."""
        filters = filters or {}
        rows, more = self._fetch(object, filters)
        for key, value in filters.items():
            if rows and not any(key in row for row in rows):
                raise UpstreamError(f"CRM records for '{object}' have no '{key}'")
            wanted = str(value).casefold()
            rows = [r for r in rows if str(r.get(key, "")).casefold() == wanted]
        return rows[:limit], more or len(rows) > limit

    def _fetch(self, object: str, filters: dict) -> tuple[RecordList, bool]:
        """The records of one list reply, and whether it says there are more."""
        method, path = self._endpoint(object, "list")
        # Merged, not params=: that would replace a query set in the profile.
        url = httpx.URL(path).copy_merge_params(filters)
        resp = self._request(method, url)
        try:
            data = resp.json()
        except ValueError:
            raise UpstreamError("CRM list response is not JSON") from None
        rows = data.get("results") if isinstance(data, dict) else data
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise UpstreamError(
                'CRM list response is neither a list of records nor {"results": [...]}'
            )
        return rows, _has_more(resp, data, len(rows))

    def run_template(self, template: dict, params: dict) -> RecordList:
        raise NotImplementedError(
            "RestCRM.run_template: REST/SaaS CRMs do not execute ad-hoc SQL. "
            "Define a server-side report or saved view in your CRM and map it "
            "here, or use the SQLite adapter for local relational/time-series "
            "analytics."
        )

    def health(self) -> dict:
        # No base_url: /healthz/crm is public, and the URL can carry a
        # tenant id or credential.
        return {
            "status": "configured" if self.base_url else "unconfigured",
            "adapter": "rest",
        }
