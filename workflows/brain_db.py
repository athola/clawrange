"""Brain database layer — SQLite + FTS5 + content hashing.

Contract-first: all brain operations defined here.
The FastAPI router (brain.py) is a thin wrapper over this module.
"""

import functools
import hashlib
import inspect
import json
import logging
import os
import re
import sqlite3
import struct
import threading
import uuid
from datetime import UTC, datetime, timedelta
from enum import StrEnum, nonmember
from typing import Any

from clock import utcnow_iso


class PageType(StrEnum):
    CLIENT = "client"
    SYSTEM = "system"
    INCIDENT = "incident"
    DECISION = "decision"
    NOTE = "note"
    PERSON = "person"
    COMPANY = "company"
    PROJECT = "project"


class TaskStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"  # closed with a question for the operator
    CANCELLED = "cancelled"

    # Still in the queue: can be claimed, completed or cancelled.
    OPEN = nonmember(frozenset({"pending", "active"}))
    # Statuses a worker may close a task with (complete_task).
    RESULTS = nonmember(frozenset({"completed", "failed", "blocked"}))
    # A finished answer: cancelling it would discard the result.
    DONE = nonmember(frozenset({"completed", "failed"}))


class LinkType(StrEnum):
    REFERENCES = "references"
    PARENT_OF = "parent_of"
    INCIDENT_OF = "incident_of"
    RELATED_TO = "related_to"
    WORKS_AT = "works_at"
    KNOWS = "knows"


def _content_hash(title: str, compiled: str) -> str:
    return hashlib.sha256(f"{title}\x00{compiled}".encode()).hexdigest()


def _split_long_paragraph(para: str, max_words: int) -> list[str]:
    """Pieces of at most ``max_words``, cut at sentence boundaries."""
    sentences = []
    for sent in re.split(r"(?<=[.!?])\s+", para):
        # Unpunctuated text (logs, JSON, run-on prose) is one huge
        # "sentence": cut it into max_words windows.
        sw_words = sent.split()
        if len(sw_words) <= max_words:
            sentences.append(sent)
            continue
        for i in range(0, len(sw_words), max_words):
            sentences.append(" ".join(sw_words[i : i + max_words]))
    pieces: list[str] = []
    sent_buf: list[str] = []
    sent_words = 0
    for sent in sentences:
        sw = len(sent.split())
        if sent_words + sw <= max_words:
            sent_buf.append(sent)
            sent_words += sw
        else:
            if sent_buf:
                pieces.append(" ".join(sent_buf))
            sent_buf = [sent]
            sent_words = sw
    if sent_buf:
        pieces.append(" ".join(sent_buf))
    return pieces


def _with_overlap(raw_chunks: list[str], overlap_words: int) -> list[str]:
    """Each chunk after the first, led by the end of the one before it."""
    if overlap_words <= 0 or len(raw_chunks) <= 1:
        return raw_chunks

    result = [raw_chunks[0]]
    for i in range(1, len(raw_chunks)):
        prev_words = raw_chunks[i - 1].split()
        overlap = (
            " ".join(prev_words[-overlap_words:])
            if len(prev_words) > overlap_words
            else raw_chunks[i - 1]
        )
        result.append(f"{overlap}\n\n{raw_chunks[i]}")

    return result


def _chunk_text(text: str, max_words: int = 300, overlap_words: int = 50) -> list[str]:
    """Split text into chunks using paragraph boundaries with word-count limits.

    Strategy (gbrain-inspired, simplified for SQLite testbed):
    1. Split on paragraph breaks (double newline)
    2. Merge small paragraphs into chunks up to max_words
    3. Split oversized paragraphs at sentence boundaries
    4. Add overlap_words from previous chunk for context continuity
    """
    if not text or not text.strip():
        return []

    # Split into paragraphs
    paragraphs = re.split(r"\n\s*\n", text.strip())
    paragraphs = [p.strip() for p in paragraphs if p.strip()]

    if not paragraphs:
        return []

    # Merge small paragraphs, split large ones
    raw_chunks: list[str] = []
    current: list[str] = []
    current_words = 0

    for para in paragraphs:
        words = para.split()
        if current_words + len(words) <= max_words:
            current.append(para)
            current_words += len(words)
        else:
            if current:
                raw_chunks.append("\n\n".join(current))
            # If single paragraph exceeds max_words, split at sentence boundaries
            if len(words) > max_words:
                pieces = _split_long_paragraph(para, max_words)
                raw_chunks.extend(pieces[:-1])
                # The last piece stays open: the next paragraph may still fit.
                current = pieces[-1:]
                current_words = sum(len(piece.split()) for piece in current)
            else:
                current = [para]
                current_words = len(words)

    if current:
        raw_chunks.append("\n\n".join(current))

    if not raw_chunks:
        return []

    return _with_overlap(raw_chunks, overlap_words)


MAX_SEARCH_LIMIT = 100
MAX_GRAPH_NODES = 500  # pages one graph search returns
MAX_KNN = 4096  # the most neighbours sqlite-vec returns for one query
PULSE_SEEN_DAYS = 30  # how long a delivered pulse thread is remembered
PROMOTION_WINDOW_DAYS = 14  # how long subreddit hits count towards promotion

# Chunks the embedding provider refused (per model table), so the backfill
# stops re-sending them. A rewritten chunk gets a new id and is tried again;
# prune_orphan_embeddings drops the stale row. Additive: a brain.db made
# before this table existed gains it on the next init_db.
_EMBEDDING_REJECTS_DDL = """
    CREATE TABLE IF NOT EXISTS embedding_rejects (
        vec_table    TEXT NOT NULL,
        chunk_id     INTEGER NOT NULL,
        rejected_at  TEXT NOT NULL,
        PRIMARY KEY (vec_table, chunk_id)
    )
"""

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def clamp_limit(limit: int) -> int:
    """A search limit forced into 1..MAX_SEARCH_LIMIT.

    Every search path clamps: sqlite-vec rejects a knn k above 4096 or below
    0, which an unchecked ?limit= turned into a 500.
    """
    return max(1, min(int(limit), MAX_SEARCH_LIMIT))


def _connect(db_path: str) -> tuple[sqlite3.Connection, str | None]:
    """Connect to SQLite and attempt to load sqlite-vec extension.

    Returns (connection, vec_error): vec_error is None when vector search is
    available, else the reason the extension failed to load. Search then
    degrades to keyword-only, so the failure is logged loudly and kept for
    /healthz rather than swallowed.
    """
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Without this, INSERT OR REPLACE deletes a row without firing its DELETE
    # trigger, which is what keeps the ledger and paper tables append-only.
    conn.execute("PRAGMA recursive_triggers=ON")

    vec_error: str | None = None
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
    except Exception as exc:  # ImportError, AttributeError, sqlite3.Error...
        vec_error = f"{type(exc).__name__}: {exc}"
        logging.getLogger("clawrange.brain").error(
            "sqlite-vec unavailable, vector search disabled: %s", vec_error
        )

    return conn, vec_error


def rrf_fuse(
    rankings: list[list[str]],
    k: int = 60,
    weights: list[float] | None = None,
) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion: score(slug) = sum_i weight_i / (k + rank_i).

    Ranks are 0-based. Ties keep first-seen order (rankings are walked in
    order and the sort is stable). Shared by search_hybrid and the
    retrieval eval, so both rank identically.
    """
    if weights is None:
        weights = [1.0] * len(rankings)
    if len(weights) != len(rankings):
        raise ValueError("one weight per ranking")
    scores: dict[str, float] = {}
    for ranking, weight in zip(rankings, weights, strict=True):
        for rank, slug in enumerate(ranking):
            scores[slug] = scores.get(slug, 0.0) + weight / (k + rank)
    return sorted(scores.items(), key=lambda item: item[1], reverse=True)


class NameTaken(sqlite3.IntegrityError):
    """Another row already holds this name or repo; the text says which."""


# Reddit's own rule. The names go into a web search's site filter
# (reddit.com/r/<name>), where a wrong one finds nothing and says nothing.
SUBREDDIT_PATTERN = r"^[A-Za-z0-9_]{2,21}$"


def _bare_subreddit(name: str) -> str:
    """The name without spaces around it or a leading "r/"."""
    return re.sub(r"^/?r/", "", name.strip(), flags=re.IGNORECASE)


def clean_subreddits(names: list[str]) -> list[str]:
    """Bare names, each once. ValueError for one no subreddit can have."""
    out: dict[str, str] = {}
    for name in names:
        bare = _bare_subreddit(name)
        if not re.fullmatch(SUBREDDIT_PATTERN, bare):
            raise ValueError(f"not a subreddit name: {name!r}")
        out.setdefault(bare.lower(), bare)
    return list(out.values())


def project_list(project: dict[str, Any] | None, key: str) -> list[str]:
    """Decode a project's JSON-list column (topics, subreddits, search_terms).

    Tolerant by design: a missing, null, malformed or non-list value is an
    empty list (logged), so one bad row can't abort a whole generator run.
    """
    raw = (project or {}).get(key)
    try:
        value = raw if isinstance(raw, list) else json.loads(raw or "[]")
    except (TypeError, ValueError):
        logging.getLogger("clawrange.brain").warning(
            "project %s: malformed %s column", (project or {}).get("slug"), key
        )
        return []
    items = [str(x) for x in value] if isinstance(value, list) else []
    # Older versions stored these names as typed.
    return [_bare_subreddit(s) for s in items] if key == "subreddits" else items


class BrainDB:
    def __init__(self, db_path: str = "/data/brain.db"):
        self._db_path = db_path
        # Chunking knobs (the retrieval eval varies them; production uses
        # the defaults). Changing them re-chunks pages on their next upsert.
        self.chunk_max_words = 300
        self.chunk_overlap_words = 50
        # Ensure parent directory exists
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn, self._vec_error = _connect(db_path)
        self._has_vec = self._vec_error is None
        # One connection is shared by FastAPI's threadpool and the event loop.
        # Every public method holds this lock (see _serialize_methods below)
        # so one thread's commit() can't commit another's half-done write.
        self._lock = threading.RLock()
        self._vec_table: str | None = None  # set by use_vector_table()

    def init_db(self) -> None:
        """Create what is missing, then bring an older database up to date."""
        self._create_core_tables()
        self._create_fts_triggers()
        self._create_marketing_tables()
        self._create_alert_table()
        self._create_research_tables()
        self._create_state_tables()
        self._create_ledger_tables()
        self._create_paper_tables()
        self._run_migrations()
        self._conn.commit()

    def _create_core_tables(self) -> None:
        """Pages, tasks, links and tags, with the full-text index."""
        conn = self._conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS pages (
                slug          TEXT PRIMARY KEY,
                title         TEXT NOT NULL,
                page_type     TEXT NOT NULL,
                compiled      TEXT DEFAULT '',
                content_hash  TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS timeline (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                page_slug   TEXT NOT NULL REFERENCES pages(slug) ON DELETE CASCADE,
                content     TEXT NOT NULL,
                source      TEXT DEFAULT '',
                created_at  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id           TEXT PRIMARY KEY,
                description  TEXT NOT NULL,
                priority     INTEGER DEFAULT 3,
                status       TEXT DEFAULT 'pending',
                source       TEXT DEFAULT 'system',
                result       TEXT,
                created_at   TEXT NOT NULL,
                completed_at TEXT,
                claimed_at   TEXT
            );

            CREATE TABLE IF NOT EXISTS links (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                from_slug   TEXT NOT NULL REFERENCES pages(slug) ON DELETE CASCADE,
                to_slug     TEXT NOT NULL REFERENCES pages(slug) ON DELETE CASCADE,
                link_type   TEXT NOT NULL DEFAULT 'related_to',
                created_at  TEXT NOT NULL,
                UNIQUE(from_slug, to_slug, link_type)
            );

            CREATE TABLE IF NOT EXISTS tags (
                id   INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            );

            CREATE TABLE IF NOT EXISTS page_tags (
                page_slug TEXT NOT NULL REFERENCES pages(slug) ON DELETE CASCADE,
                tag_id    INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
                UNIQUE(page_slug, tag_id)
            );

            CREATE TABLE IF NOT EXISTS page_versions (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                page_slug     TEXT NOT NULL REFERENCES pages(slug) ON DELETE CASCADE,
                compiled      TEXT NOT NULL,
                content_hash  TEXT NOT NULL,
                created_at    TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS content_chunks (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                page_slug     TEXT NOT NULL REFERENCES pages(slug) ON DELETE CASCADE,
                chunk_index   INTEGER NOT NULL,
                content       TEXT NOT NULL,
                content_hash  TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                UNIQUE(page_slug, chunk_index)
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts
                USING fts5(slug, title, compiled);
        """)
        conn.execute(_EMBEDDING_REJECTS_DDL)

    def _create_fts_triggers(self) -> None:
        """Keep the full-text index in step with pages."""
        conn = self._conn
        # FTS5 sync triggers — standalone FTS, managed via triggers
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
                INSERT INTO pages_fts(slug, title, compiled)
                    VALUES (new.slug, new.title, new.compiled);
            END;
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
                DELETE FROM pages_fts WHERE slug = old.slug;
            END;
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS pages_au AFTER UPDATE ON pages BEGIN
                DELETE FROM pages_fts WHERE slug = old.slug;
                INSERT INTO pages_fts(slug, title, compiled)
                    VALUES (new.slug, new.title, new.compiled);
            END;
        """)

    def _create_marketing_tables(self) -> None:
        """Projects, schedules and what the scanners remember between runs."""
        conn = self._conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS projects (
                slug         TEXT PRIMARY KEY,
                owner        TEXT NOT NULL,
                repo         TEXT NOT NULL,
                topics       TEXT NOT NULL DEFAULT '[]',
                subreddits   TEXT NOT NULL DEFAULT '[]',
                search_terms TEXT NOT NULL DEFAULT '[]',
                posture      TEXT NOT NULL DEFAULT '',
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                UNIQUE(owner, repo)
            );

            CREATE TABLE IF NOT EXISTS schedules (
                id           TEXT PRIMARY KEY,
                name         TEXT NOT NULL UNIQUE,
                kind         TEXT NOT NULL,
                cron         TEXT NOT NULL,
                kwargs       TEXT NOT NULL DEFAULT '{}',
                paused       INTEGER NOT NULL DEFAULT 0,
                last_run     TEXT,
                last_status  TEXT,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deal_observations (
                source       TEXT NOT NULL,
                listing_id   TEXT NOT NULL,
                target       TEXT NOT NULL,
                price        REAL NOT NULL,
                observed_at  TEXT NOT NULL,
                title        TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(source, listing_id)
            );
            CREATE INDEX IF NOT EXISTS idx_deal_obs_target
                ON deal_observations(target, observed_at);

            CREATE TABLE IF NOT EXISTS scan_cache (
                kind         TEXT NOT NULL,
                external_id  TEXT NOT NULL,
                project_slug TEXT,
                seen_at      TEXT NOT NULL,
                price        REAL,  -- what a deal cost when it was reported
                PRIMARY KEY(kind, external_id, project_slug)
            );

            -- One value per name, for state a source keeps between runs
            -- (the newest Reddit post id the web search has returned), and
            -- what the owner deleted (see was_removed).
            CREATE TABLE IF NOT EXISTS source_marks (
                name       TEXT PRIMARY KEY,
                value      TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)

    def _create_alert_table(self) -> None:
        """The log of messages sent to Telegram."""
        conn = self._conn
        conn.executescript("""
            -- Every message sent to Telegram (TR-030), so the Claude
            -- connector can show the same alerts. A failed send retried
            -- with the same text updates its row (attempts). Pruned daily
            -- past ALERT_MAX_AGE_DAYS.
            CREATE TABLE IF NOT EXISTS alerts (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                source     TEXT NOT NULL,
                text       TEXT NOT NULL,
                delivered  INTEGER NOT NULL,
                attempts   INTEGER NOT NULL DEFAULT 1,
                caught_up_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_alerts_updated ON alerts(updated_at);
        """)

    def _create_research_tables(self) -> None:
        """Subreddit yield per project, and saved research sessions."""
        conn = self._conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS subreddit_stats (
                subreddit       TEXT NOT NULL,
                project_slug    TEXT NOT NULL,
                hits            INTEGER NOT NULL DEFAULT 0,
                impressions     INTEGER NOT NULL DEFAULT 0,
                first_hit_at    TEXT,
                last_hit_at     TEXT,
                last_searched_at TEXT,
                is_curated      INTEGER NOT NULL DEFAULT 0,
                promoted_at     TEXT,
                window_hits     INTEGER NOT NULL DEFAULT 0,
                window_start_at TEXT,
                PRIMARY KEY (subreddit, project_slug)
            );

            CREATE TABLE IF NOT EXISTS research_sessions (
                id           TEXT PRIMARY KEY,
                topic        TEXT NOT NULL,
                channels     TEXT NOT NULL DEFAULT '[]',
                status       TEXT NOT NULL DEFAULT 'pending',
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                errors       TEXT
            );

            CREATE TABLE IF NOT EXISTS research_findings (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id   TEXT NOT NULL REFERENCES research_sessions(id)
                ON DELETE CASCADE,
                source       TEXT NOT NULL,
                channel      TEXT NOT NULL,
                title        TEXT NOT NULL DEFAULT '',
                url          TEXT NOT NULL DEFAULT '',
                relevance    REAL NOT NULL DEFAULT 0,
                summary      TEXT NOT NULL DEFAULT '',
                metadata     TEXT NOT NULL DEFAULT '{}',
                created_at   TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_research_findings_session
                ON research_findings(session_id);
        """)

    def _create_state_tables(self) -> None:
        """Persona learnings and the homelab watch state."""
        conn = self._conn
        conn.execute("""
            CREATE TABLE IF NOT EXISTS persona_learnings (
                id          TEXT PRIMARY KEY,
                profile     TEXT NOT NULL,
                kind        TEXT NOT NULL,
                target      TEXT,
                content     TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                source      TEXT NOT NULL DEFAULT 'feedback',
                task_id     TEXT,
                created_at  TEXT NOT NULL,
                decided_at  TEXT
            )
        """)

        # Homelab watch state (watcher memory, source health, alert outbox).
        # Private topology: never stored as brain pages, which get embedded.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS homelab_state (
                key         TEXT PRIMARY KEY,
                value       TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
        """)

    def _create_ledger_tables(self) -> None:
        """The income ledger and its append-only triggers."""
        conn = self._conn
        # Income ledger (TR-022): append-only money and hours entries, read
        # and written by ledger/store.py. Never brain pages, which get
        # embedded and searched; never sent to an LLM except as aggregates.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ledger_entries (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_ts        TEXT NOT NULL,
                effective_date  TEXT NOT NULL,
                book            TEXT NOT NULL,
                kind            TEXT NOT NULL
                    CHECK (kind IN ('income', 'expense', 'hours')),
                amount_minor    INTEGER NOT NULL CHECK (amount_minor >= 0),
                currency        TEXT NOT NULL DEFAULT 'USD',
                qty             TEXT,
                counterparty    TEXT NOT NULL,
                category        TEXT,
                note            TEXT,
                source          TEXT NOT NULL DEFAULT 'chat',
                source_id       TEXT,
                reverses_id     INTEGER REFERENCES ledger_entries(id),
                prev_hash       TEXT NOT NULL,
                hash            TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_source_id"
            " ON ledger_entries(source, source_id) WHERE source_id IS NOT NULL"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_reverses"
            " ON ledger_entries(reverses_id) WHERE reverses_id IS NOT NULL"
        )
        for verb, name in (
            ("UPDATE", "ledger_no_update"),
            ("DELETE", "ledger_no_delete"),
        ):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {name}
                BEFORE {verb} ON ledger_entries
                BEGIN SELECT RAISE(ABORT, 'ledger_entries is append-only'); END
            """)

    def _create_paper_tables(self) -> None:
        """The paper-trading events and their append-only triggers."""
        conn = self._conn
        # Paper sleeves (TR-023): its own append-only, hash-chained table,
        # never mixed with ledger money. One event per (track, bar, kind).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS paper_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_ts    TEXT NOT NULL,
                track       TEXT NOT NULL,
                rule_hash   TEXT NOT NULL,
                bar_date    TEXT NOT NULL,
                event       TEXT NOT NULL CHECK (event IN
                    ('register', 'signal', 'fill', 'distribution', 'mark')),
                payload     TEXT NOT NULL,
                prev_hash   TEXT NOT NULL,
                hash        TEXT NOT NULL,
                UNIQUE (track, bar_date, event)
            )
        """)
        for verb, name in (
            ("UPDATE", "paper_no_update"),
            ("DELETE", "paper_no_delete"),
        ):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {name}
                BEFORE {verb} ON paper_events
                BEGIN SELECT RAISE(ABORT, 'paper_events is append-only'); END
            """)

    def _run_migrations(self) -> None:
        """Add columns that databases from older versions lack.

        Each ALTER commits by itself, so a start killed half way leaves only
        the first ones: every step checks for itself whether it is done.
        """
        conn = self._conn
        # Databases created before claimed_at existed: add it in place. The
        # stale-active reaper needs the claim time, not the creation time.
        task_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        if "claimed_at" not in task_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN claimed_at TEXT")
        # Likewise for alerts and the catch-up summary (TR-033).
        alert_cols = {r[1] for r in conn.execute("PRAGMA table_info(alerts)")}
        if "caught_up_at" not in alert_cols:
            conn.execute("ALTER TABLE alerts ADD COLUMN caught_up_at TEXT")
        # A backup from before 14 Nov 2026 can lack the listing's title.
        deal_cols = {r[1] for r in conn.execute("PRAGMA table_info(deal_observations)")}
        if "title" not in deal_cols:
            conn.execute(
                "ALTER TABLE deal_observations ADD COLUMN title TEXT NOT NULL"
                " DEFAULT ''"
            )
        # Marks from before the price was kept stay valid without one.
        seen_cols = {r[1] for r in conn.execute("PRAGMA table_info(scan_cache)")}
        if "price" not in seen_cols:
            conn.execute("ALTER TABLE scan_cache ADD COLUMN price REAL")
        # The promotion window, apart from the totals the digest shows. It
        # starts where the old rule counted from: the first hit.
        sub_cols = {r[1] for r in conn.execute("PRAGMA table_info(subreddit_stats)")}
        if "window_hits" not in sub_cols:
            conn.execute(
                "ALTER TABLE subreddit_stats ADD COLUMN window_hits INTEGER"
                " NOT NULL DEFAULT 0"
            )
        if "window_start_at" not in sub_cols:
            conn.execute("ALTER TABLE subreddit_stats ADD COLUMN window_start_at TEXT")
        # Every hit recorded since the columns exist sets the window's start.
        conn.execute(
            "UPDATE subreddit_stats SET window_hits = hits,"
            " window_start_at = first_hit_at"
            " WHERE window_start_at IS NULL AND first_hit_at IS NOT NULL"
        )
        # NULL for sessions stored before: whether a channel failed is unknown.
        session_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(research_sessions)")
        }
        if "errors" not in session_cols:
            conn.execute("ALTER TABLE research_sessions ADD COLUMN errors TEXT")

    # ─── Internal helpers ────────────────────────────────────────

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return dict(row)

    def _write_unique(self, taken: str, sql: str, params: tuple) -> None:
        """Run a write; a value another row must not share is NameTaken."""
        try:
            self._conn.execute(sql, params)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorname != "SQLITE_CONSTRAINT_UNIQUE":
                raise
            raise NameTaken(taken) from exc

    # ─── Page CRUD ───────────────────────────────────────────────

    def upsert_page(
        self,
        slug: str,
        title: str,
        page_type: PageType | str,
        compiled: str = "",
    ) -> dict[str, Any]:
        # An unknown type raises ValueError instead of being stored as-is.
        pt = PageType(page_type).value
        now = utcnow_iso()
        chash = _content_hash(title, compiled)

        existing = self._conn.execute(
            "SELECT content_hash, page_type FROM pages WHERE slug = ?", (slug,)
        ).fetchone()

        if existing and existing["content_hash"] == chash:
            # Same text: no new version or chunks, only a changed type is saved.
            if existing["page_type"] != pt:
                self._conn.execute(
                    "UPDATE pages SET page_type=?, updated_at=? WHERE slug=?",
                    (pt, now, slug),
                )
                self._conn.commit()
            page = self._conn.execute(
                "SELECT * FROM pages WHERE slug = ?", (slug,)
            ).fetchone()
            return self._row_to_dict(page)

        if existing:
            self._conn.execute(
                "UPDATE pages SET title=?, page_type=?, compiled=?, "
                "content_hash=?, updated_at=? WHERE slug=?",
                (title, pt, compiled, chash, now, slug),
            )
        else:
            self._conn.execute(
                "INSERT INTO pages (slug, title, page_type, compiled, "
                "content_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (slug, title, pt, compiled, chash, now, now),
            )

        # Always record a version for the new content
        self._conn.execute(
            "INSERT INTO page_versions (page_slug, compiled, "
            "content_hash, created_at) VALUES (?, ?, ?, ?)",
            (slug, compiled, chash, now),
        )

        # Chunks for the embedding pipeline, in the same transaction: a page
        # saved without them is skipped as unchanged when it is saved again.
        self._rechunk_page(slug)
        self._conn.commit()

        page = self._conn.execute(
            "SELECT * FROM pages WHERE slug = ?", (slug,)
        ).fetchone()
        return self._row_to_dict(page)

    def get_page(self, slug: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM pages WHERE slug = ?", (slug,)
        ).fetchone()
        return self._row_to_dict(row) if row else None

    def delete_page(self, slug: str) -> bool:
        cursor = self._conn.execute("DELETE FROM pages WHERE slug = ?", (slug,))
        self._conn.commit()
        return cursor.rowcount > 0

    def list_pages(
        self,
        page_type: PageType | str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if page_type:
            pt = page_type.value if isinstance(page_type, PageType) else page_type
            rows = self._conn.execute(
                "SELECT * FROM pages WHERE page_type = ? "
                "ORDER BY updated_at DESC LIMIT ?",
                (pt, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM pages ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    # ─── Page Versions ───────────────────────────────────────────

    def get_page_versions(self, slug: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM page_versions WHERE page_slug = ? ORDER BY created_at DESC",
            (slug,),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    # ─── Content Chunks ─────────────────────────────────────────

    def _rechunk_page(self, slug: str) -> None:
        """Re-chunk a page's content. Called on upsert, which commits.

        Idempotent: uses content_hash to skip unchanged chunks.
        """
        page = self.get_page(slug)
        if not page:
            return

        text = (
            f"{page['title']}\n\n{page['compiled']}"
            if page["compiled"]
            else page["title"]
        )
        chunks = _chunk_text(text, self.chunk_max_words, self.chunk_overlap_words)

        now = utcnow_iso()
        for idx, content in enumerate(chunks):
            chash = hashlib.sha256(content.encode()).hexdigest()
            existing = self._conn.execute(
                "SELECT content_hash FROM content_chunks WHERE page_slug = ? "
                "AND chunk_index = ?",
                (slug, idx),
            ).fetchone()
            if existing and existing["content_hash"] == chash:
                continue

            self._conn.execute(
                """INSERT OR REPLACE INTO content_chunks
                   (page_slug, chunk_index, content, content_hash, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (slug, idx, content, chash, now),
            )

        # Remove stale chunks beyond the new chunk count (all of them when the
        # page has no text left)
        self._conn.execute(
            "DELETE FROM content_chunks WHERE page_slug = ? AND chunk_index >= ?",
            (slug, len(chunks)),
        )

    def get_chunks(self, slug: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM content_chunks WHERE page_slug = ? ORDER BY chunk_index",
            (slug,),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    # ─── Embeddings (one sqlite-vec table per model) ─────────────

    def vec_status(self) -> dict[str, Any]:
        """Whether sqlite-vec loaded, and why not when it didn't (for /healthz)."""
        return {"enabled": self._has_vec, "reason": self._vec_error}

    def health_counts(self) -> dict[str, int]:
        """Page and vector counts for /healthz, read under the lock."""
        pages = self._conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
        return {"pages": pages, "vectors": self.embedding_count()}

    def use_vector_table(self, table: str, dim: int) -> bool:
        """Point vector storage and search at ``table`` (created if missing).

        Each embedding model+dimension has its own table, because vectors
        from different models aren't comparable. Returns False when
        sqlite-vec is unavailable (keyword search still works).
        """
        if not self._has_vec or not re.fullmatch(r"vec_[a-z0-9_]+", table):
            self._vec_table = None
            return False
        self._conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING vec0("
            f"chunk_id INTEGER PRIMARY KEY, vector float[{int(dim)}] "
            "distance_metric=cosine)"
        )
        # Normally made by init_db; repeated so a caller that skipped it
        # still gets a working missing_embeddings().
        self._conn.execute(_EMBEDDING_REJECTS_DDL)
        self._conn.commit()
        self._vec_table = table
        return True

    def store_embeddings(self, rows: list[tuple[int, list[float]]]) -> int:
        """Store (chunk_id, vector) pairs in the active table, one commit.

        A chunk stored before, or twice in ``rows``, keeps its last vector.
        """
        if self._vec_table is None or not rows:
            return 0
        latest = dict(rows)
        # vec0 ignores OR REPLACE: a repeated id fails the whole batch.
        self._conn.executemany(
            f"DELETE FROM {self._vec_table} WHERE chunk_id = ?",
            [(cid,) for cid in latest],
        )
        self._conn.executemany(
            f"INSERT INTO {self._vec_table} (chunk_id, vector) VALUES (?, ?)",
            [(cid, struct.pack(f"{len(v)}f", *v)) for cid, v in latest.items()],
        )
        self._conn.commit()
        return len(latest)

    def missing_embeddings(self, limit: int = 256) -> list[dict[str, Any]]:
        """Chunks with no vector in the active table (id, content).

        Skips chunks the provider rejected for this table, so one bad chunk
        can't hold the head of the queue forever.
        """
        if self._vec_table is None:
            return []
        rows = self._conn.execute(
            f"SELECT cc.id, cc.content FROM content_chunks cc "
            f"WHERE cc.id NOT IN (SELECT chunk_id FROM {self._vec_table}) "
            "AND cc.id NOT IN (SELECT chunk_id FROM embedding_rejects "
            "WHERE vec_table = ?) "
            "ORDER BY cc.id LIMIT ?",
            (self._vec_table, limit),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def mark_embedding_rejected(self, chunk_ids: list[int]) -> int:
        """Record chunks the provider refused to embed for the active table."""
        if self._vec_table is None or not chunk_ids:
            return 0
        now = utcnow_iso()
        self._conn.executemany(
            "INSERT OR REPLACE INTO embedding_rejects "
            "(vec_table, chunk_id, rejected_at) VALUES (?, ?, ?)",
            [(self._vec_table, cid, now) for cid in chunk_ids],
        )
        self._conn.commit()
        return len(chunk_ids)

    def prune_orphan_embeddings(self) -> int:
        """Drop vectors whose chunk no longer exists (re-chunked pages).

        Also forgets rejections of chunks that are gone (in every table).
        """
        if self._vec_table is None:
            return 0
        cur = self._conn.execute(
            f"DELETE FROM {self._vec_table} "
            "WHERE chunk_id NOT IN (SELECT id FROM content_chunks)"
        )
        self._conn.execute(
            "DELETE FROM embedding_rejects "
            "WHERE chunk_id NOT IN (SELECT id FROM content_chunks)"
        )
        self._conn.commit()
        return cur.rowcount

    def embedding_count(self) -> int:
        if self._vec_table is None:
            return 0
        return self._conn.execute(f"SELECT COUNT(*) FROM {self._vec_table}").fetchone()[
            0
        ]

    def search_vector(
        self, query_vector: list[float], limit: int = 10
    ) -> list[dict[str, Any]]:
        """Find chunks nearest to query_vector using cosine distance.

        Returns page-level results with the best matching chunk snippet.
        """
        if self._vec_table is None:
            return []
        limit = clamp_limit(limit)
        blob = struct.pack(f"{len(query_vector)}f", *query_vector)
        # One long page, or vectors whose chunk was rewritten, can take every
        # place, so ask for more until enough pages came back.
        k = limit * 2
        pages = self._nearest_pages(blob, k)
        if len(pages) < limit:
            most = min(self.embedding_count(), MAX_KNN)
            while len(pages) < limit and k < most:
                k = min(k * 2, most)
                pages = self._nearest_pages(blob, k)
        return pages[:limit]

    def _nearest_pages(self, blob: bytes, k: int) -> list[dict[str, Any]]:
        """The pages of the k nearest vectors, each with its best chunk."""
        rows = self._conn.execute(
            f"""
            SELECT ce.chunk_id, ce.distance,
                   cc.page_slug, cc.content, cc.chunk_index,
                   p.title, p.page_type
            FROM {self._vec_table} ce
            JOIN content_chunks cc ON cc.id = ce.chunk_id
            JOIN pages p ON p.slug = cc.page_slug
            WHERE ce.vector MATCH ?
            AND k = ?
            ORDER BY ce.distance
            """,
            (blob, k),
        ).fetchall()

        pages: dict[str, dict[str, Any]] = {}
        for row in rows:
            pages.setdefault(
                row["page_slug"],
                {
                    "slug": row["page_slug"],
                    "title": row["title"],
                    "page_type": row["page_type"],
                    "snippet": row["content"][:200],
                    "score": 1.0 - row["distance"],  # cosine distance -> similarity
                    "match_type": "vector",
                },
            )
        return list(pages.values())

    def has_embeddings(self) -> bool:
        """True when the active model's table holds vectors to search."""
        return self.embedding_count() > 0

    # ─── Timeline ────────────────────────────────────────────────

    def append_timeline(
        self, page_slug: str, content: str, source: str = ""
    ) -> dict[str, Any]:
        now = utcnow_iso()
        cursor = self._conn.execute(
            "INSERT INTO timeline (page_slug, content, source, created_at) "
            "VALUES (?, ?, ?, ?)",
            (page_slug, content, source, now),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM timeline WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        return self._row_to_dict(row)

    def get_timeline(self, page_slug: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM timeline WHERE page_slug = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (page_slug, limit),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    # ─── FTS5 Keyword Search ─────────────────────────────────────

    def search_keyword(
        self, query: str, limit: int = 10, match: str = "all"
    ) -> list[dict[str, Any]]:
        """BM25 keyword search over whole pages.

        ``match="all"`` requires every word (FTS5's implicit AND);
        ``match="any"`` ORs them, so a question still finds a page that
        shares only some of its words, ranked by BM25.
        """
        if match not in ("all", "any"):
            raise ValueError(f"match must be 'all' or 'any', not {match!r}")
        # Treat user input as plain words: quote each token so FTS5 operators
        # and stray quotes/parens can't raise a syntax error (a 500). Control
        # characters (a NUL ends the FTS5 string early) become word breaks.
        query = _CONTROL_CHARS.sub(" ", query)
        tokens = [t.replace('"', '""') for t in query.split()]
        tokens = [t for t in tokens if t.strip('"')]
        if not tokens:
            return []
        joiner = " OR " if match == "any" else " "
        query = joiner.join(f'"{t}"' for t in tokens)
        limit = clamp_limit(limit)
        try:
            rows = self._conn.execute(
                """
                SELECT p.slug, p.title, p.page_type, p.compiled,
                       snippet(pages_fts, 2, '...', '...', '...', 32) as snippet,
                       pages_fts.rank as score
                FROM pages_fts
                JOIN pages p ON pages_fts.slug = p.slug
                WHERE pages_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (query, limit),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            # Escaping above should make this unreachable; a query FTS5 still
            # refuses has no keyword matches rather than being a server error.
            # A missing index, a locked database or a disk error is not "no
            # matches", so it is raised.
            if not str(exc).startswith("fts5: syntax error"):
                raise
            logging.getLogger("clawrange.brain").warning(
                "FTS5 rejected query %r: %s", query[:200], exc
            )
            return []
        return [self._row_to_dict(r) for r in rows]

    def search_hybrid(
        self,
        query: str,
        query_vector: list[float] | None = None,
        limit: int = 10,
        k: int = 60,
        kw_weight: float = 1.0,
        vec_weight: float = 1.0,
        depth: int | None = None,
        kw_match: str | None = None,
    ) -> list[dict[str, Any]]:
        """Hybrid search combining keyword (FTS5) + vector (sqlite-vec) with RRF.

        ``depth`` is how many pages each retriever contributes before fusion
        (default ``2 * limit``); the weights scale each retriever's RRF
        share. ``kw_match`` is passed to search_keyword; by default it is
        "all" when a query vector is available and "any" when it is not,
        because AND-matching alone misses most natural-language questions
        (retrieval eval: hit@1 0.21 vs 0.79 on the fixture set). Falls back to
        keyword-only if vector is unavailable or query_vector is None.
        """
        limit = clamp_limit(limit)
        depth = clamp_limit(depth or limit * 2)
        use_vec = bool(query_vector) and self._vec_table is not None
        match = kw_match or ("all" if use_vec else "any")
        kw_results = self.search_keyword(query, limit=depth, match=match)

        vec_results = []
        if use_vec and query_vector:
            vec_results = self.search_vector(query_vector, limit=depth)

        # If only one source, compute RRF scores from single ranking
        if not vec_results:
            results = []
            for rank, r in enumerate(kw_results[:limit]):
                r["match_type"] = "keyword"
                r["score"] = round(1.0 / (k + rank), 6)
                results.append(r)
            return results
        if not kw_results:
            for rank, r in enumerate(vec_results[:limit]):
                r["score"] = round(1.0 / (k + rank), 6)
            return vec_results[:limit]

        slug_data: dict[str, dict[str, Any]] = {}
        for r in kw_results:
            slug_data.setdefault(
                r["slug"],
                {
                    "slug": r["slug"],
                    "title": r["title"],
                    "page_type": r["page_type"],
                    "snippet": r.get("snippet", r.get("compiled", "")[:200]),
                },
            )
        for r in vec_results:
            slug_data.setdefault(
                r["slug"],
                {
                    "slug": r["slug"],
                    "title": r["title"],
                    "page_type": r["page_type"],
                    "snippet": r.get("snippet", ""),
                },
            )

        fused = rrf_fuse(
            [[r["slug"] for r in kw_results], [r["slug"] for r in vec_results]],
            k=k,
            weights=[kw_weight, vec_weight],
        )
        results = []
        for slug, score in fused[:limit]:
            entry = slug_data[slug]
            entry["score"] = round(score, 6)
            entry["match_type"] = "hybrid"
            results.append(entry)
        return results

    # ─── Links (Knowledge Graph) ─────────────────────────────────

    def add_link(
        self,
        from_slug: str,
        to_slug: str,
        link_type: LinkType | str = LinkType.RELATED_TO,
    ) -> dict[str, Any]:
        now = utcnow_iso()
        lt = link_type.value if isinstance(link_type, LinkType) else link_type
        # A duplicate link returns the one already there.
        self._conn.execute(
            "INSERT INTO links (from_slug, to_slug, link_type, created_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(from_slug, to_slug, link_type) DO NOTHING",
            (from_slug, to_slug, lt, now),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM links WHERE from_slug=? AND to_slug=? AND link_type=?",
            (from_slug, to_slug, lt),
        ).fetchone()
        return self._row_to_dict(row)

    def get_links(self, slug: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM links WHERE from_slug = ? OR to_slug = ? "
            "ORDER BY created_at DESC",
            (slug, slug),
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def delete_link(self, slug: str, link_id: int) -> bool:
        """Delete one of this page's links, whichever end the page is."""
        cursor = self._conn.execute(
            "DELETE FROM links WHERE id = ? AND (from_slug = ? OR to_slug = ?)",
            (link_id, slug, slug),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def traverse_graph(
        self,
        start_slug: str,
        depth: int = 2,
        link_type: LinkType | str | None = None,
    ) -> list[dict[str, Any]]:
        """Pages within `depth` hops (1 to 5) of a page, links read both ways.

        Breadth-first, so each page appears once, at its smallest depth and
        with one shortest path to it. Ordered by depth, then slug. Stops at
        MAX_GRAPH_NODES pages.
        """
        depth = max(1, min(depth, 5))
        lt = link_type.value if isinstance(link_type, LinkType) else link_type
        type_clause = " AND link_type = ?" if lt else ""

        paths = {start_slug: start_slug}
        frontier = [start_slug]
        nodes: list[dict[str, Any]] = []
        for hop in range(1, depth + 1):
            marks = ",".join("?" * len(frontier))
            links = self._conn.execute(
                "SELECT from_slug, to_slug FROM links "
                f"WHERE (from_slug IN ({marks}) OR to_slug IN ({marks}))"
                f"{type_clause} ORDER BY from_slug, to_slug",
                (*frontier, *frontier, *([lt] if lt else [])),
            ).fetchall()
            here = set(frontier)
            found: dict[str, str] = {}
            for a, b in links:
                for near, far in ((a, b), (b, a)):
                    if near in here and far not in paths:
                        found.setdefault(far, f"{paths[near]} -> {far}")
            frontier = sorted(found)[: MAX_GRAPH_NODES - len(nodes)]
            if not frontier:
                break
            paths.update((slug, found[slug]) for slug in frontier)
            marks = ",".join("?" * len(frontier))
            pages = self._conn.execute(
                "SELECT slug, title, page_type FROM pages "
                f"WHERE slug IN ({marks}) ORDER BY slug",
                frontier,
            ).fetchall()
            nodes += [
                {**dict(p), "depth": hop, "path": paths[p["slug"]]} for p in pages
            ]
        return nodes

    # ─── Tags ────────────────────────────────────────────────────

    def _ensure_tag(self, name: str) -> int:
        """The tag's id, created if new. The caller commits."""
        row = self._conn.execute(
            "SELECT id FROM tags WHERE name = ?", (name,)
        ).fetchone()
        if row:
            return row["id"]
        cursor = self._conn.execute("INSERT INTO tags (name) VALUES (?)", (name,))
        rowid = cursor.lastrowid
        assert rowid is not None, "INSERT produced no rowid"
        return rowid

    def set_tags(self, page_slug: str, tag_names: list[str]) -> list[str]:
        # Remove existing tags
        self._conn.execute("DELETE FROM page_tags WHERE page_slug = ?", (page_slug,))
        # Add new tags
        for name in tag_names:
            tag_id = self._ensure_tag(name)
            self._conn.execute(
                "INSERT OR IGNORE INTO page_tags (page_slug, tag_id) VALUES (?, ?)",
                (page_slug, tag_id),
            )
        self._conn.commit()
        return self.get_tags(page_slug)

    def get_tags(self, page_slug: str) -> list[str]:
        rows = self._conn.execute(
            """
            SELECT t.name FROM tags t
            JOIN page_tags pt ON t.id = pt.tag_id
            WHERE pt.page_slug = ?
            ORDER BY t.name
            """,
            (page_slug,),
        ).fetchall()
        return [r["name"] for r in rows]

    def remove_tag(self, page_slug: str, tag_name: str) -> bool:
        cursor = self._conn.execute(
            """
            DELETE FROM page_tags
            WHERE page_slug = ? AND tag_id = (SELECT id FROM tags WHERE name = ?)
            """,
            (page_slug, tag_name),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def list_all_tags(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT t.name, COUNT(pt.page_slug) as count
            FROM tags t
            LEFT JOIN page_tags pt ON t.id = pt.tag_id
            GROUP BY t.id
            ORDER BY t.name
            """
        ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    # ─── Task Queue (Persistent) ─────────────────────────────────

    def create_task(
        self, description: str, priority: int = 3, source: str = "system"
    ) -> dict[str, Any]:
        now = utcnow_iso()
        task_id = str(uuid.uuid4())[:8]
        priority = max(1, min(5, priority))
        self._conn.execute(
            "INSERT INTO tasks (id, description, priority, status, source, created_at) "
            "VALUES (?, ?, ?, 'pending', ?, ?)",
            (task_id, description, priority, source, now),
        )
        self._conn.commit()
        result = self.get_task(task_id)
        assert result is not None, "task not found after write"
        return result

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        return self._row_to_dict(row) if row else None

    def list_tasks(self, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE status = ? "
                "ORDER BY priority ASC, created_at ASC",
                (status,),
            ).fetchall()
        else:
            # Open tasks first (pending, then active), then everything closed.
            rows = self._conn.execute(
                "SELECT * FROM tasks ORDER BY CASE status WHEN ? THEN 0 "
                "WHEN ? THEN 1 ELSE 2 END, priority ASC, created_at ASC",
                (TaskStatus.PENDING, TaskStatus.ACTIVE),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def claim_task(self, task_id: str) -> dict[str, Any]:
        task = self.get_task(task_id)
        if not task:
            raise ValueError("Task not found")
        if task["status"] != "pending":
            raise ValueError(f"Task is {task['status']}, not pending")
        # The status predicate makes the claim atomic: if another consumer
        # claimed it between the read above and this write, nothing changes.
        cur = self._conn.execute(
            "UPDATE tasks SET status = 'active', claimed_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (utcnow_iso(), task_id),
        )
        self._conn.commit()
        if cur.rowcount != 1:
            raise ValueError("Task was claimed by another consumer")
        result = self.get_task(task_id)
        assert result is not None, "task not found after write"
        return result

    def complete_task(
        self, task_id: str, result: str, status: str = "completed"
    ) -> dict[str, Any]:
        if status not in TaskStatus.RESULTS:
            raise ValueError("Status must be completed, failed or blocked")
        now = utcnow_iso()
        # Only open tasks can be completed: a terminal result is final and a
        # cancelled task stays cancelled.
        open_marks = ", ".join("?" * len(TaskStatus.OPEN))
        cur = self._conn.execute(
            "UPDATE tasks SET status=?, result=?, completed_at=? "
            f"WHERE id=? AND status IN ({open_marks})",
            (str(status), result, now, task_id, *sorted(TaskStatus.OPEN)),
        )
        self._conn.commit()
        if cur.rowcount != 1:
            existing = self.get_task(task_id)
            if not existing:
                raise ValueError("Task not found")
            raise ValueError(f"Task is {existing['status']}, cannot complete")
        updated = self.get_task(task_id)
        assert updated is not None, "task not found after write"
        return updated

    def release_task(self, task_id: str) -> dict[str, Any]:
        """Return a claimed task to the queue (active back to pending)."""
        cur = self._conn.execute(
            "UPDATE tasks SET status = ?, claimed_at = NULL "
            "WHERE id = ? AND status = ?",
            (TaskStatus.PENDING, task_id, TaskStatus.ACTIVE),
        )
        self._conn.commit()
        task = self.get_task(task_id)
        if not task:
            raise ValueError("Task not found")
        if cur.rowcount != 1:
            raise ValueError(f"Task is {task['status']}, not active")
        return task

    def fail_stale_active(self, hours: float) -> list[dict[str, Any]]:
        """Fail tasks claimed more than `hours` ago that no worker finished.

        A worker that dies between claim and complete (the tome bridge on a
        connection error) leaves its task active forever. Rows claimed before
        claimed_at existed fall back to their creation time.
        """
        cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        rows = self._conn.execute(
            "SELECT id FROM tasks WHERE status = ? "
            "AND COALESCE(claimed_at, created_at) < ?",
            (TaskStatus.ACTIVE, cutoff),
        ).fetchall()
        note = f"Failed: still active after {hours:g}h; no worker completed it."
        now = utcnow_iso()
        reaped = []
        for row in rows:
            cur = self._conn.execute(
                "UPDATE tasks SET status = ?, result = ?, completed_at = ? "
                "WHERE id = ? AND status = ?",
                (TaskStatus.FAILED, note, now, row["id"], TaskStatus.ACTIVE),
            )
            if cur.rowcount == 1:
                reaped.append(row["id"])
        self._conn.commit()
        return [t for t in (self.get_task(i) for i in reaped) if t]

    def update_priority(self, task_id: str, priority: int) -> dict[str, Any]:
        task = self.get_task(task_id)
        if not task:
            raise ValueError("Task not found")
        priority = max(1, min(5, priority))
        self._conn.execute(
            "UPDATE tasks SET priority = ? WHERE id = ?", (priority, task_id)
        )
        self._conn.commit()
        result = self.get_task(task_id)
        assert result is not None, "task not found after write"
        return result

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        task = self.get_task(task_id)
        if not task:
            raise ValueError("Task not found")
        if task["status"] in TaskStatus.DONE:
            raise ValueError(f"Task already {task['status']}")
        self._conn.execute(
            "UPDATE tasks SET status = ? WHERE id = ?",
            (TaskStatus.CANCELLED, task_id),
        )
        self._conn.commit()
        result = self.get_task(task_id)
        assert result is not None, "task not found after write"
        return result

    # ─── Projects (marketing orchestrator) ───────────────────────

    def list_projects(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM projects ORDER BY slug").fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_project(self, slug: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE slug = ?", (slug,)
        ).fetchone()
        return self._row_to_dict(row) if row else None

    def upsert_project(
        self,
        slug: str,
        owner: str,
        repo: str,
        topics: list[str] | None = None,
        subreddits: list[str] | None = None,
        search_terms: list[str] | None = None,
        posture: str = "",
    ) -> dict[str, Any]:
        """Create or replace a project. ValueError for a subreddit name that
        cannot exist, NameTaken when another project tracks the repo."""
        now = utcnow_iso()
        self._write_unique(
            f"another project already tracks {owner}/{repo}",
            """INSERT INTO projects (slug, owner, repo, topics, subreddits,
               search_terms, posture, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(slug) DO UPDATE SET
                 owner=excluded.owner, repo=excluded.repo,
                 topics=excluded.topics, subreddits=excluded.subreddits,
                 search_terms=excluded.search_terms, posture=excluded.posture,
                 updated_at=excluded.updated_at""",
            (
                slug,
                owner,
                repo,
                json.dumps(topics or []),
                json.dumps(clean_subreddits(subreddits or [])),
                json.dumps(search_terms or []),
                posture,
                now,
                now,
            ),
        )
        self._note_removal("project", slug, removed=False)
        self._conn.commit()
        result = self.get_project(slug)
        assert result is not None, "project not found after write"
        return result

    def delete_project(self, slug: str) -> bool:
        cursor = self._conn.execute("DELETE FROM projects WHERE slug = ?", (slug,))
        if cursor.rowcount:
            self._note_removal("project", slug, removed=True)
        self._conn.commit()
        return cursor.rowcount > 0

    def add_project_subreddit(self, slug: str, subreddit: str) -> bool:
        """Append a subreddit to the project's `subreddits` list,
        idempotent (case-insensitive). Returns True if newly added.
        Used by auto-promotion to fold an emerging sub into the
        curated list without losing the rest of the project's
        configuration."""
        proj = self.get_project(slug)
        if not proj:
            return False
        subs = project_list(proj, "subreddits")
        existing = {s.lower() for s in subs}
        if subreddit.lower() in existing:
            return False
        subs.append(subreddit)
        self._conn.execute(
            "UPDATE projects SET subreddits=?, updated_at=? WHERE slug=?",
            (json.dumps(subs), utcnow_iso(), slug),
        )
        self._conn.commit()
        return True

    # ─── Schedules (marketing orchestrator) ──────────────────────

    def list_schedules(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM schedules ORDER BY name").fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        """The schedule with this id, else the one with this name."""
        row = self._conn.execute(
            "SELECT * FROM schedules WHERE id = ? OR name = ? ORDER BY id = ? DESC",
            (schedule_id, schedule_id, schedule_id),
        ).fetchone()
        return self._row_to_dict(row) if row else None

    def upsert_schedule(
        self,
        schedule_id: str,
        name: str,
        kind: str,
        cron: str,
        kwargs: dict | None = None,
    ) -> dict[str, Any]:
        """Create or replace a schedule. NameTaken when another one, with
        another id, has the name."""
        now = utcnow_iso()
        self._write_unique(
            f"another schedule is already named '{name}'",
            """INSERT INTO schedules (id, name, kind, cron, kwargs,
               created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, kind=excluded.kind,
                 cron=excluded.cron, kwargs=excluded.kwargs,
                 updated_at=excluded.updated_at""",
            (schedule_id, name, kind, cron, json.dumps(kwargs or {}), now, now),
        )
        self._note_removal("schedule", schedule_id, removed=False)
        self._conn.commit()
        result = self.get_schedule(schedule_id)
        assert result is not None, "schedule not found after write"
        return result

    def update_schedule_status(
        self, schedule_id: str, last_run: str | None, last_status: str
    ) -> None:
        """Raises ValueError when no schedule has ``schedule_id``: a status
        written under the wrong id would otherwise vanish silently."""
        cur = self._conn.execute(
            "UPDATE schedules SET last_run=?, last_status=?, updated_at=? WHERE id=?",
            (last_run, last_status, utcnow_iso(), schedule_id),
        )
        self._conn.commit()
        if cur.rowcount == 0:
            raise ValueError(f"Schedule not found: {schedule_id}")

    def set_schedule_paused(
        self, schedule_id: str, paused: bool
    ) -> dict[str, Any] | None:
        self._conn.execute(
            "UPDATE schedules SET paused=?, updated_at=? WHERE id=?",
            (1 if paused else 0, utcnow_iso(), schedule_id),
        )
        self._conn.commit()
        return self.get_schedule(schedule_id)

    def delete_schedule(self, schedule_id: str) -> bool:
        cursor = self._conn.execute(
            "DELETE FROM schedules WHERE id = ?", (schedule_id,)
        )
        if cursor.rowcount:
            self._note_removal("schedule", schedule_id, removed=True)
        self._conn.commit()
        return cursor.rowcount > 0

    # ─── Deal price history ─────────────────────────────────────

    def record_deal_observation(
        self, source: str, listing_id: str, target: str, price: float, title: str = ""
    ) -> None:
        """Record a matched asking price once per listing (first sighting)."""
        self._conn.execute(
            """INSERT OR IGNORE INTO deal_observations
               (source, listing_id, target, price, observed_at, title)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (source, listing_id, target, float(price), utcnow_iso(), title),
        )
        self._conn.commit()

    @property
    def conn(self) -> sqlite3.Connection:
        """The open connection, for stores that own their own tables
        (``ledger/store.py``). Brain pages and tasks go through methods.
        Hold ``lock`` around any use: the connection is shared."""
        return self._conn

    @property
    def lock(self) -> threading.RLock:
        """The RLock every public method holds; outside stores take it too."""
        return self._lock

    def homelab_load(self, key: str) -> tuple[dict | None, bool]:
        """(value, unreadable): absent is (None, False), a row that is not a
        JSON object is (None, True)."""
        row = self._conn.execute(
            "SELECT value FROM homelab_state WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None, False
        try:
            value = json.loads(row[0])
        except ValueError:
            return None, True
        return (value, False) if isinstance(value, dict) else (None, True)

    def homelab_get(self, key: str) -> dict | None:
        """The stored JSON object for ``key``, or None (absent or unreadable)."""
        return self.homelab_load(key)[0]

    def homelab_put(self, key: str, value: dict) -> None:
        self.homelab_put_many({key: value})

    def homelab_put_many(self, items: dict[str, dict]) -> None:
        """Store several keys in one transaction: all land or none do."""
        now = utcnow_iso()
        try:
            for key, value in items.items():
                self._conn.execute(
                    """INSERT INTO homelab_state (key, value, updated_at)
                       VALUES (?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET
                         value = excluded.value, updated_at = excluded.updated_at""",
                    (key, json.dumps(value), now),
                )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def deal_observations(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT source, listing_id, target, price, observed_at, title"
            " FROM deal_observations"
        ).fetchall()
        return [dict(r) for r in rows]

    # ─── Scan Cache (dedup) ─────────────────────────────────────

    def mark_seen(
        self,
        kind: str,
        external_id: str,
        project_slug: str | None = None,
        price: float | None = None,
    ) -> None:
        # Without a project every call adds a row: NULLs never conflict.
        self._conn.execute(
            """INSERT OR IGNORE INTO scan_cache (kind, external_id,
               project_slug, seen_at, price)
               VALUES (?, ?, ?, ?, ?)""",
            (kind, external_id, project_slug, utcnow_iso(), price),
        )
        self._conn.commit()

    def seen_price(self, kind: str, external_id: str) -> float | None:
        """The lowest price this item was marked seen at, None if none is known."""
        row = self._conn.execute(
            "SELECT MIN(price) FROM scan_cache WHERE kind=? AND external_id=?",
            (kind, external_id),
        ).fetchone()
        return row[0]

    def is_seen(
        self, kind: str, external_id: str, project_slug: str | None = None
    ) -> bool:
        if project_slug is None:
            row = self._conn.execute(
                "SELECT 1 FROM scan_cache WHERE kind=? AND external_id=? "
                "AND project_slug IS NULL",
                (kind, external_id),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT 1 FROM scan_cache WHERE kind=? AND external_id=? "
                "AND project_slug=?",
                (kind, external_id, project_slug),
            ).fetchone()
        return row is not None

    def get_mark(self, name: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM source_marks WHERE name=?", (name,)
        ).fetchone()
        return row[0] if row else None

    def set_mark(self, name: str, value: str) -> None:
        self._conn.execute(
            """INSERT INTO source_marks (name, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET value=excluded.value,
               updated_at=excluded.updated_at""",
            (name, value, utcnow_iso()),
        )
        self._conn.commit()

    def _note_removal(self, kind: str, key: str, *, removed: bool) -> None:
        """Remember that the owner deleted a project or schedule, or forget it
        because it exists again. Part of the caller's transaction."""
        name = f"removed:{kind}:{key}"
        self._conn.execute("DELETE FROM source_marks WHERE name = ?", (name,))
        if removed:
            now = utcnow_iso()
            self._conn.execute(
                "INSERT INTO source_marks (name, value, updated_at) VALUES (?, ?, ?)",
                (name, now, now),
            )

    def was_removed(self, kind: str, key: str) -> bool:
        """Whether the owner deleted this project or schedule, so seeding must
        not bring it back."""
        return self.get_mark(f"removed:{kind}:{key}") is not None

    def prune_scan_cache(self, max_age_days: int = 14) -> int:
        now = datetime.now(UTC)
        # A pulse thread can look fresh for longer (TR-029), and one that was
        # forgotten by then would be delivered again.
        pulse_days = max(max_age_days, PULSE_SEEN_DAYS)
        cursor = self._conn.execute(
            "DELETE FROM scan_cache WHERE seen_at < ?"
            " AND (kind != 'reddit_pulse' OR seen_at < ?)",
            (
                (now - timedelta(days=max_age_days)).isoformat(),
                (now - timedelta(days=pulse_days)).isoformat(),
            ),
        )
        self._conn.commit()
        return cursor.rowcount

    # ─── Alert log (TR-030) ──────────────────────────────────────

    # Longer than any report seen so far (a long one is split into
    # 4000-char messages), short enough that one row stays small. A longer
    # text is cut and ends in ALERT_CUT_MARK.
    ALERT_TEXT_MAX = 16_000
    ALERT_CUT_MARK = "\n[cut]"
    # A failed send retried within this window joins its earlier row.
    ALERT_RETRY_WINDOW = timedelta(hours=24)

    def record_alert(self, source: str, text: str, delivered: bool) -> int:
        """Record one message sent to Telegram; returns its row id.

        A retry of an undelivered message (same source and text, within
        ALERT_RETRY_WINDOW) updates that row and counts the attempt. So does
        a later, separate send of the same text: the row cannot tell the
        two apart, and one row beats a pile of copies. A message whose text
        changes between tries (the watchdog's stall alert carries its
        minutes) is a new row each time. A text over ALERT_TEXT_MAX is cut,
        marked, and never merged: two cut reports can share their start.
        """
        cut = len(text) > self.ALERT_TEXT_MAX
        if cut:
            keep = self.ALERT_TEXT_MAX - len(self.ALERT_CUT_MARK)
            text = text[:keep] + self.ALERT_CUT_MARK
        now = utcnow_iso()
        since = (datetime.now(UTC) - self.ALERT_RETRY_WINDOW).isoformat()
        row = None
        if not cut:
            row = self._conn.execute(
                """SELECT id FROM alerts WHERE source=? AND text=? AND delivered=0
                   AND updated_at >= ? ORDER BY id DESC LIMIT 1""",
                (source, text, since),
            ).fetchone()
        if row is not None:
            self._conn.execute(
                """UPDATE alerts SET delivered=?, attempts=attempts+1,
                   updated_at=? WHERE id=?""",
                (int(delivered), now, row[0]),
            )
            self._conn.commit()
            return int(row[0])
        cursor = self._conn.execute(
            """INSERT INTO alerts (created_at, updated_at, source, text, delivered)
               VALUES (?, ?, ?, ?, ?)""",
            (now, now, source, text, int(delivered)),
        )
        self._conn.commit()
        return int(cursor.lastrowid or 0)

    @staticmethod
    def _alert_window(
        hours: int, source: str | None, delivered: bool | None = None
    ) -> tuple[str, list[Any]]:
        """WHERE clause and params for alerts in the past ``hours``."""
        since = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        where: list[str] = ["updated_at >= ?"]
        params: list[Any] = [since]
        if source:
            where.append("source = ?")
            params.append(source)
        if delivered is not None:
            where.append("delivered = ?")
            params.append(int(delivered))
        return " AND ".join(where), params

    def list_alerts(
        self, hours: int = 24, limit: int = 20, source: str | None = None
    ) -> list[dict[str, Any]]:
        """Alerts sent (or last retried) in the past ``hours``, newest first."""
        where, params = self._alert_window(hours, source)
        rows = self._conn.execute(
            "SELECT id, created_at, updated_at, source, text, delivered, attempts, "
            "caught_up_at "
            f"FROM alerts WHERE {where} ORDER BY updated_at DESC, id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        return [{**dict(r), "delivered": bool(r["delivered"])} for r in rows]

    def missed_alerts(
        self, since: datetime, exclude: tuple[str, ...] = ()
    ) -> list[dict[str, Any]]:
        """Undelivered alerts last tried at or after ``since``, oldest first,
        leaving out the ``exclude`` sources."""
        marks = ",".join("?" * len(exclude))
        rows = self._conn.execute(
            "SELECT id, created_at, updated_at, source, text FROM alerts "
            f"WHERE delivered=0 AND updated_at >= ? AND source NOT IN ({marks}) "
            "ORDER BY created_at, id",
            (since.isoformat(), *exclude),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_caught_up(self, ids: list[int]) -> None:
        """These alerts reached the owner another way: count them delivered.

        ``caught_up_at`` keeps the difference from a first-hand delivery."""
        now = utcnow_iso()
        self._conn.executemany(
            "UPDATE alerts SET delivered=1, caught_up_at=? WHERE id=? AND delivered=0",
            [(now, i) for i in ids],
        )
        self._conn.commit()

    def settle_superseded_alerts(self, sources: tuple[str, ...]) -> int:
        """Settle failed rows of senders that retry with a changed text.

        Their next message that got through carried the news, as its own row.
        Commits at once, whether or not a summary is sent afterwards."""
        marks = ",".join("?" * len(sources))
        cursor = self._conn.execute(
            f"""UPDATE alerts SET delivered=1, caught_up_at=?
                WHERE delivered=0 AND source IN ({marks}) AND EXISTS (
                    SELECT 1 FROM alerts AS later
                    WHERE later.source = alerts.source AND later.delivered=1
                      AND later.caught_up_at IS NULL
                      AND later.updated_at > alerts.updated_at)""",
            (utcnow_iso(), *sources),
        )
        self._conn.commit()
        return cursor.rowcount

    def count_alerts(
        self,
        hours: int = 24,
        source: str | None = None,
        delivered: bool | None = None,
    ) -> int:
        """How many alerts list_alerts would return with no limit; with
        ``delivered``, only the ones Telegram did (True) or did not take."""
        where, params = self._alert_window(hours, source, delivered)
        row = self._conn.execute(
            f"SELECT count(*) FROM alerts WHERE {where}", params
        ).fetchone()
        return int(row[0])

    def oldest_undelivered(
        self, hours: int = 24, source: str | None = None
    ) -> str | None:
        """First attempt of the oldest alert in the window Telegram never took."""
        where, params = self._alert_window(hours, source, delivered=False)
        row = self._conn.execute(
            f"SELECT min(created_at) FROM alerts WHERE {where}", params
        ).fetchone()
        return row[0]

    def prune_alerts(self, max_age_days: int = 30) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=max_age_days)
        cursor = self._conn.execute(
            "DELETE FROM alerts WHERE updated_at < ?", (cutoff.isoformat(),)
        )
        self._conn.commit()
        return cursor.rowcount

    # ─── Subreddit Stats ─────────────────────────────────────────

    def record_subreddit_search(
        self, subreddit: str, project_slug: str, is_curated: bool = False
    ) -> None:
        """Record one search impression for a (subreddit, project) pair."""
        self.record_subreddit_searches([(subreddit, project_slug, is_curated)])

    def record_subreddit_searches(self, rows: list[tuple[str, str, bool]]) -> None:
        """Record search impressions for many (subreddit, project, curated)
        rows in one transaction.

        Each digest/pulse cycle increments impressions for every subreddit it
        searched; with hits this gives a per-(sub, project) yield rate. One
        commit per cycle instead of one per (sub, project) pair.
        """
        now = utcnow_iso()
        self._conn.executemany(
            """INSERT INTO subreddit_stats
                 (subreddit, project_slug, hits, impressions,
                  last_searched_at, is_curated)
               VALUES (?, ?, 0, 1, ?, ?)
               ON CONFLICT(subreddit, project_slug) DO UPDATE SET
                 impressions = impressions + 1,
                 last_searched_at = excluded.last_searched_at,
                 is_curated = MAX(is_curated, excluded.is_curated)""",
            [
                (sub.lower().strip(), slug, now, 1 if curated else 0)
                for sub, slug, curated in rows
            ],
        )
        self._conn.commit()

    def record_subreddit_hit(self, subreddit: str, project_slug: str) -> None:
        """Record one relevance hit for a (subreddit, project) pair.

        ``hits`` is the total ever, which the digest shows. ``window_hits``
        counts towards promotion and starts again when its window is over.
        """
        sub = subreddit.lower().strip()
        now = utcnow_iso()
        self._conn.execute(
            """INSERT INTO subreddit_stats
                 (subreddit, project_slug, hits, impressions,
                  first_hit_at, last_hit_at, window_hits, window_start_at)
               VALUES (:sub, :slug, 1, 0, :now, :now, 1, :now)
               ON CONFLICT(subreddit, project_slug) DO UPDATE SET
                 hits = hits + 1,
                 first_hit_at = COALESCE(first_hit_at, :now),
                 last_hit_at = :now,
                 window_hits = IIF(window_start_at >= :cutoff, window_hits + 1, 1),
                 window_start_at =
                   IIF(window_start_at >= :cutoff, window_start_at, :now)""",
            {
                "sub": sub,
                "slug": project_slug,
                "now": now,
                "cutoff": (
                    datetime.now(UTC) - timedelta(days=PROMOTION_WINDOW_DAYS)
                ).isoformat(),
            },
        )
        self._conn.commit()

    def list_subreddit_stats(
        self,
        project_slug: str | None = None,
        curated_only: bool | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return (sub, project) stat rows ordered by hits desc."""
        clauses = []
        params: list[Any] = []
        if project_slug is not None:
            clauses.append("project_slug = ?")
            params.append(project_slug)
        if curated_only is True:
            clauses.append("is_curated = 1")
        elif curated_only is False:
            clauses.append("is_curated = 0")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = self._conn.execute(
            f"""SELECT * FROM subreddit_stats {where}
                ORDER BY hits DESC, last_hit_at DESC
                LIMIT ?""",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]

    def find_promotion_candidates(
        self,
        project_slug: str,
        min_hits: int = 5,
        window_days: int = PROMOTION_WINDOW_DAYS,
    ) -> list[dict[str, Any]]:
        """Non-curated subs with >= min_hits in one window of window_days:
        sustained yield, as opposed to a few hits spread over months.
        Returned rows are eligible for auto-promotion into the project's
        subreddits list."""
        rows = self._conn.execute(
            """SELECT * FROM subreddit_stats
               WHERE project_slug = ?
                 AND is_curated = 0
                 AND promoted_at IS NULL
                 AND window_hits >= ?
                 AND CAST(
                       (julianday(last_hit_at) - julianday(window_start_at))
                     AS INTEGER) <= ?
               ORDER BY hits DESC""",
            (project_slug, min_hits, window_days),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_subreddit_promoted(self, subreddit: str, project_slug: str) -> None:
        """Stamp the (sub, project) row as promoted. Caller is
        responsible for also adding the sub to the project's
        `subreddits` JSON array via add_project_subreddit."""
        sub = subreddit.lower().strip()
        self._conn.execute(
            """UPDATE subreddit_stats
                 SET is_curated = 1, promoted_at = ?
               WHERE subreddit = ? AND project_slug = ?""",
            (utcnow_iso(), sub, project_slug),
        )
        self._conn.commit()

    # ─── Research Sessions (multi-source orchestrator audit trail) ─

    def create_research_session(
        self, topic: str, channels: list[str], errors: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """``errors`` maps a channel that failed to the reason."""
        now = utcnow_iso()
        session_id = str(uuid.uuid4())[:12]
        self._conn.execute(
            "INSERT INTO research_sessions "
            "(id, topic, channels, errors, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
            (
                session_id,
                topic,
                json.dumps(channels),
                json.dumps(errors or {}),
                now,
                now,
            ),
        )
        self._conn.commit()
        return self.get_research_session(session_id) or {}

    def add_research_finding(
        self,
        session_id: str,
        source: str,
        channel: str,
        title: str,
        url: str,
        relevance: float,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        now = utcnow_iso()
        cursor = self._conn.execute(
            "INSERT INTO research_findings "
            "(session_id, source, channel, title, url, relevance, summary, "
            " metadata, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                source,
                channel,
                title,
                url,
                float(relevance),
                summary,
                json.dumps(metadata or {}),
                now,
            ),
        )
        self._conn.execute(
            "UPDATE research_sessions SET updated_at=? WHERE id=?",
            (now, session_id),
        )
        self._conn.commit()
        return cursor.lastrowid or 0

    def complete_research_session(self, session_id: str) -> dict[str, Any]:
        now = utcnow_iso()
        self._conn.execute(
            "UPDATE research_sessions SET status='complete', updated_at=? WHERE id=?",
            (now, session_id),
        )
        self._conn.commit()
        return self.get_research_session(session_id) or {}

    def get_research_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM research_sessions WHERE id=?", (session_id,)
        ).fetchone()
        if not row:
            return None
        session = self._row_to_dict(row)
        session["channels"] = json.loads(session.get("channels") or "[]")
        session["errors"] = json.loads(session["errors"] or "null")
        finding_rows = self._conn.execute(
            "SELECT * FROM research_findings WHERE session_id=? ORDER BY id ASC",
            (session_id,),
        ).fetchall()
        findings = []
        for fr in finding_rows:
            f = self._row_to_dict(fr)
            f["metadata"] = json.loads(f.get("metadata") or "{}")
            findings.append(f)
        session["findings"] = findings
        session["finding_count"] = len(findings)
        return session

    def list_research_sessions(self, limit: int = 25) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT s.id, s.topic, s.channels, s.errors, s.status, s.created_at, "
            "       s.updated_at, "
            "       (SELECT COUNT(*) FROM research_findings rf "
            "          WHERE rf.session_id = s.id) AS finding_count "
            "FROM research_sessions s "
            "ORDER BY s.created_at DESC "
            "LIMIT ?",
            (max(1, limit),),
        ).fetchall()
        out = []
        for r in rows:
            d = self._row_to_dict(r)
            d["channels"] = json.loads(d.get("channels") or "[]")
            d["errors"] = json.loads(d["errors"] or "null")
            out.append(d)
        return out

    # ─── Persona Learnings ───────────────────────────────────────

    def create_learning(
        self,
        profile: str,
        kind: str,
        target: str | None,
        content: str,
        source: str = "feedback",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        lid = str(uuid.uuid4())[:8]
        now = utcnow_iso()
        self._conn.execute(
            "INSERT INTO persona_learnings "
            "(id, profile, kind, target, content, status, source, task_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
            (lid, profile, kind, target, content, source, task_id, now),
        )
        self._conn.commit()
        result = self.get_learning(lid)
        assert result is not None, "learning not found after write"
        return result

    def get_learning(self, learning_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM persona_learnings WHERE id = ?", (learning_id,)
        ).fetchone()
        return self._row_to_dict(row) if row else None

    def list_learnings(
        self, profile: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM persona_learnings"
        clauses, params = [], []
        if profile:
            clauses.append("profile = ?")
            params.append(profile)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY created_at DESC"
        rows = self._conn.execute(q, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def set_learning_status(self, learning_id: str, status: str) -> dict[str, Any]:
        self._conn.execute(
            "UPDATE persona_learnings SET status = ?, decided_at = ? WHERE id = ?",
            (status, utcnow_iso(), learning_id),
        )
        self._conn.commit()
        result = self.get_learning(learning_id)
        assert result is not None, "learning not found after write"
        return result


def _serialize_methods(cls: type) -> type:
    """Wrap every public BrainDB method in the instance's RLock.

    A method that fails part way rolls back the transaction it opened: left
    open, the next method's commit would store the half-done write. One that
    was already open belongs to the caller (a method calling another, or a
    holder of ``lock``), who commits or rolls it back.
    """
    for name, fn in list(vars(cls).items()):
        if name.startswith("_") or not inspect.isfunction(fn):
            continue

        def make(f):
            @functools.wraps(f)
            def locked(self, *args, **kwargs):
                with self._lock:
                    had_transaction = self._conn.in_transaction
                    try:
                        return f(self, *args, **kwargs)
                    except BaseException:
                        if self._conn.in_transaction and not had_transaction:
                            self._conn.rollback()
                        raise

            return locked

        setattr(cls, name, make(fn))
    return cls


_serialize_methods(BrainDB)
