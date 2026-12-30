"""SQLite CRM — the default, fully-testable backend.

Contract-first like ``brain_db``: all SQL lives here. Leads + activities
tables give both relational (group/count) and time-series (bucketed over
``created_at`` / ``ts``) query substrates. Query templates execute over a
read-only connection so a misconfigured template can never mutate data.
"""

from __future__ import annotations

import logging
import sqlite3
import threading

from clock import utcnow_iso

from .adapter import CRMAdapter, RecordList, UpsertCount

logger = logging.getLogger("clawrange.crm")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT,
    email      TEXT UNIQUE,
    phone      TEXT,
    source     TEXT,
    status     TEXT NOT NULL DEFAULT 'new',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activities (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER REFERENCES leads(id),
    kind    TEXT,
    detail  TEXT,
    ts      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leads_created ON leads(created_at);
CREATE INDEX IF NOT EXISTS idx_leads_email_nocase ON leads(email COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS idx_activities_ts ON activities(ts);
"""

LEAD_COLUMNS = (
    "name",
    "email",
    "phone",
    "source",
    "status",
    "created_at",
    "updated_at",
)
# Columns with a UNIQUE index; ON CONFLICT(col) requires one. Keep in sync
# with _SCHEMA. tenant_profile validates connector sinks against these.
UNIQUE_LEAD_KEYS = frozenset({"email"})
OBJECTS = frozenset({"leads"})  # objects upsert() writes
_ACTIVITY_COLUMNS = ("id", "lead_id", "kind", "detail", "ts")
MAX_TEMPLATE_ROWS = 1000


class SQLiteCRM(CRMAdapter):
    def __init__(self, path: str):
        self.path = path
        self._conn: sqlite3.Connection | None = None
        # Writes from the threadpool and the scheduler share one connection;
        # serialize them so one thread's commit can't flush another's batch.
        self._lock = threading.RLock()

    # ─── lifecycle ────────────────────────────────────────────────

    def init(self) -> None:
        # check_same_thread=False: FastAPI serves sync endpoints from a
        # threadpool while APScheduler fires jobs from its own thread. The
        # service runs a single uvicorn worker (hard requirement), so there
        # is no cross-process contention; SQLite's own locking plus short,
        # infrequent writes make cross-thread use of this one connection safe.
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA)
        conn.commit()
        self._conn = conn

    def _rw(self) -> sqlite3.Connection:
        if self._conn is None:
            self.init()
        assert self._conn is not None
        return self._conn

    def _ro(self) -> sqlite3.Connection:
        """A read-only connection for query templates (mutation-proof)."""
        self._rw()  # ensure file + schema exist
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    # ─── writes ───────────────────────────────────────────────────

    def upsert(self, object: str, records: list[dict], upsert_key: str) -> int:
        if object not in OBJECTS:
            raise ValueError(f"SQLiteCRM only supports object 'leads', got '{object}'")
        if upsert_key not in UNIQUE_LEAD_KEYS:
            raise ValueError(
                f"upsert_key '{upsert_key}' must be a unique lead column "
                f"({', '.join(sorted(UNIQUE_LEAD_KEYS))})"
            )
        with self._lock:
            conn = self._rw()
            try:
                written = self._upsert_rows(conn, records, upsert_key)
            except Exception:
                conn.rollback()  # never leave half a batch pending
                raise
            conn.commit()
            return written

    def _upsert_rows(self, conn, records: list[dict], upsert_key: str) -> UpsertCount:
        now = utcnow_iso()
        new = changed = 0
        for rec in records:
            # A blank value never erases a stored one, or breaks NOT NULL.
            row = {k: rec[k] for k in LEAD_COLUMNS if rec.get(k) not in (None, "")}
            row.setdefault("created_at", now)
            row["updated_at"] = now
            # No status default here: the schema's DEFAULT 'new' covers
            # inserts, and an explicit 'new' would reset a worked lead's
            # status through ON CONFLICT ... SET status=excluded.status.
            if upsert_key not in row:
                logger.warning("crm.upsert: skipping record missing %s", upsert_key)
                continue
            stored = self._stored_key(conn, upsert_key, row[upsert_key])
            if stored is not None:
                row[upsert_key] = stored
            cols = list(row)
            placeholders = ", ".join(f":{c}" for c in cols)
            data = [c for c in cols if c not in (upsert_key, "created_at")]
            updates = ", ".join(f"{c}=excluded.{c}" for c in data)
            # updated_at says when a lead changed, not when a sync last saw it.
            differs = " OR ".join(
                f"excluded.{c} IS NOT leads.{c}" for c in data if c != "updated_at"
            )
            sql = (
                f"INSERT INTO leads ({', '.join(cols)}) VALUES ({placeholders}) "
                f"ON CONFLICT({upsert_key}) DO UPDATE SET {updates} "
                f"WHERE {differs or 0}"
            )
            wrote = conn.execute(sql, row).rowcount
            if stored is None:
                new += wrote
            else:
                changed += wrote
        return UpsertCount(new, changed)

    @staticmethod
    def _stored_key(conn, upsert_key: str, value: str) -> str | None:
        """The key as an existing lead spells it, ignoring case; None for a
        new lead.

        So ``ann@x.test`` updates ``Ann@X.test``. Older databases may hold
        both: an exact match wins, then the oldest, and neither is merged.
        """
        found = conn.execute(
            f"SELECT {upsert_key} FROM leads WHERE {upsert_key} = ? COLLATE NOCASE"
            f" ORDER BY {upsert_key} = ? DESC, id LIMIT 1",
            (value, value),
        ).fetchone()
        return found[0] if found else None

    # ─── reads ────────────────────────────────────────────────────

    def list(
        self, object: str, filters: dict | None = None, limit: int = 100
    ) -> list[dict]:
        if object not in ("leads", "activities"):
            raise ValueError(f"unknown object '{object}'")
        conn = self._rw()
        where = ""
        params: list = []
        if filters:
            clauses = []
            allowed = LEAD_COLUMNS if object == "leads" else _ACTIVITY_COLUMNS
            for k, v in filters.items():
                if k not in allowed:
                    raise ValueError(f"unknown filter column '{k}' for {object}")
                clauses.append(f"{k} = ?")
                params.append(v)
            where = " WHERE " + " AND ".join(clauses)
        order = "created_at DESC" if object == "leads" else "ts DESC"
        sql = f"SELECT * FROM {object}{where} ORDER BY {order} LIMIT ?"
        params.append(limit)
        return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def run_template(self, template: dict, params: dict) -> RecordList:
        sql = (template or {}).get("sql", "")
        _guard_readonly(sql)
        conn = self._ro()
        try:
            # The authorizer is the real guard: on this connection SQLite
            # refuses to compile anything but reads, whatever the text says.
            conn.set_authorizer(_read_only_authorizer)
            try:
                cur = conn.execute(sql, params or {})
            except sqlite3.DatabaseError as exc:
                raise ValueError(f"template SQL rejected: {exc}") from exc
            return [dict(r) for r in cur.fetchmany(MAX_TEMPLATE_ROWS)]
        finally:
            conn.close()

    def health(self) -> dict:
        try:
            conn = self._rw()
            leads = conn.execute("SELECT COUNT(*) AS n FROM leads").fetchone()["n"]
            return {
                "status": "ok",
                "adapter": "sqlite",
                "path": self.path,
                "leads": leads,
            }
        except Exception as exc:
            # The message can name the DB path; keep it in the log.
            logger.warning("crm health: sqlite unavailable: %s", exc)
            return {"status": "error", "adapter": "sqlite", "error": type(exc).__name__}


def _guard_readonly(sql: str) -> None:
    """Reject anything that is not a single read-only SELECT/WITH statement.

    Defense in depth: ``run_template`` also executes on a ``mode=ro``
    connection, but a clear error at the template layer beats a cryptic
    sqlite ``readonly database`` error and blocks multi-statement payloads.
    """
    s = (sql or "").strip().rstrip(";").lstrip()
    if not s:
        raise ValueError("template SQL is empty")
    lowered = s.lower()
    if not (lowered.startswith("select") or lowered.startswith("with")):
        raise ValueError(f"template SQL must be read-only SELECT, got: {sql[:40]!r}")
    # No stacked statements (a remaining ';' means a second statement).
    if ";" in s:
        raise ValueError("template SQL must be a single statement (no ';')")
    # No keyword blacklist: substring matching both missed real mutations and
    # rejected harmless string literals. _read_only_authorizer enforces
    # read-only at compile time on the mode=ro connection.


def check_template_sql(sql: str, params: dict) -> str:
    """Compile template SQL without a CRM database; ValueError when it could
    never run. Returns a warning, or "", for a table or column the bundled
    schema lacks: the real database may have it.
    """
    _guard_readonly(sql)
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(_SCHEMA)
        conn.set_authorizer(_read_only_authorizer)
        try:
            conn.execute(f"EXPLAIN {sql}", params)
        except sqlite3.DatabaseError as exc:
            if str(exc).startswith(("no such table", "no such column")):
                return str(exc)
            raise ValueError(f"template SQL rejected: {exc}") from exc
        return ""
    finally:
        conn.close()


_READ_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}


def _read_only_authorizer(action, *_args) -> int:
    return sqlite3.SQLITE_OK if action in _READ_ACTIONS else sqlite3.SQLITE_DENY
