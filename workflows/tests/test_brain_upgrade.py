"""Brain database: older schemas, append-only tables, vector storage and
search, promotion windows."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

import brain_db as brain_module
from brain_db import BrainDB

# ─── Opening an older database ────────────────────────────────────

OLD_TABLES = """
    CREATE TABLE deal_observations (
        source TEXT NOT NULL, listing_id TEXT NOT NULL, target TEXT NOT NULL,
        price REAL NOT NULL, observed_at TEXT NOT NULL,
        PRIMARY KEY(source, listing_id)
    );
    INSERT INTO deal_observations VALUES ('ebay', '1', 'nas', 99.5, '2026-10-01');
    CREATE TABLE scan_cache (
        kind TEXT NOT NULL, external_id TEXT NOT NULL, project_slug TEXT,
        seen_at TEXT NOT NULL, PRIMARY KEY(kind, external_id, project_slug)
    );
    INSERT INTO scan_cache VALUES ('deal', 'ebay:1', NULL, '2026-12-20');
    CREATE TABLE subreddit_stats (
        subreddit TEXT NOT NULL, project_slug TEXT NOT NULL,
        hits INTEGER NOT NULL DEFAULT 0, impressions INTEGER NOT NULL DEFAULT 0,
        first_hit_at TEXT, last_hit_at TEXT, last_searched_at TEXT,
        is_curated INTEGER NOT NULL DEFAULT 0, promoted_at TEXT,
        PRIMARY KEY (subreddit, project_slug)
    );
"""


@pytest.fixture()
def old_path(tmp_path):
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as conn:
        conn.executescript(OLD_TABLES)
        recent = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        old = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        conn.executemany(
            "INSERT INTO subreddit_stats (subreddit, project_slug, hits, impressions,"
            " first_hit_at, last_hit_at) VALUES (?, 'p', ?, 9, ?, ?)",
            [
                ("active", 4, recent, recent),
                ("stale", 7, old, recent),
                ("searched", 0, None, None),
            ],
        )
    conn.close()
    return path


def _open(path):
    db = BrainDB(path)
    db.init_db()
    return db


def test_an_old_database_opens_with_its_rows_and_works(old_path):
    _open(old_path)._conn.close()
    db = _open(old_path)  # the second open must change nothing
    try:
        assert db.deal_observations() == [
            {
                "source": "ebay",
                "listing_id": "1",
                "target": "nas",
                "price": 99.5,
                "observed_at": "2026-10-01",
                "title": "",
            }
        ]
        assert db.is_seen("deal", "ebay:1")
        assert db.seen_price("deal", "ebay:1") is None
        db.mark_seen("deal", "ebay:1", price=50.0)
        assert db.seen_price("deal", "ebay:1") == 50.0
        db.record_deal_observation("ebay", "2", "nas", 50, "A NAS")
        assert {r["title"] for r in db.deal_observations()} == {"", "A NAS"}
        stats = {r["subreddit"]: r for r in db.list_subreddit_stats("p")}
        assert {s: r["hits"] for s, r in stats.items()} == {
            "active": 4,
            "stale": 7,
            "searched": 0,
        }
        assert {r["impressions"] for r in stats.values()} == {9}
        # A window that was open goes on; one that was over starts again.
        for sub in stats:
            db.record_subreddit_hit(sub, "p")
        assert [c["subreddit"] for c in db.find_promotion_candidates("p")] == ["active"]
        assert {r["subreddit"]: r["hits"] for r in db.list_subreddit_stats("p")} == {
            "active": 5,
            "stale": 8,
            "searched": 1,
        }
    finally:
        db._conn.close()


@pytest.mark.parametrize(
    "columns",
    [
        ["window_hits INTEGER NOT NULL DEFAULT 0"],
        ["window_hits INTEGER NOT NULL DEFAULT 0", "window_start_at TEXT"],
    ],
)
def test_an_upgrade_cut_short_is_finished_at_the_next_start(old_path, columns):
    with sqlite3.connect(old_path) as conn:
        for column in columns:
            conn.execute(f"ALTER TABLE subreddit_stats ADD COLUMN {column}")
    conn.close()
    db = _open(old_path)
    try:
        for sub in ("active", "stale", "searched"):
            db.record_subreddit_hit(sub, "p")
        assert [c["subreddit"] for c in db.find_promotion_candidates("p")] == ["active"]
    finally:
        db._conn.close()


def test_a_restart_leaves_an_open_window_alone(old_path):
    first = _open(old_path)
    first.record_subreddit_hit("stale", "p")  # its old window is over
    before = first.list_subreddit_stats("p")
    first._conn.close()
    db = _open(old_path)
    try:
        assert db.list_subreddit_stats("p") == before
    finally:
        db._conn.close()


def test_an_older_research_session_says_its_errors_were_not_kept(old_path):
    with sqlite3.connect(old_path) as conn:
        conn.execute(
            "CREATE TABLE research_sessions (id TEXT PRIMARY KEY, topic TEXT NOT NULL,"
            " channels TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT"
            " 'pending', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO research_sessions VALUES"
            " ('s1', 'nas', '[\"code\"]', 'complete', '2026-10-01', '2026-10-01')"
        )
    conn.close()
    _open(old_path)._conn.close()
    db = _open(old_path)
    try:
        session = db.get_research_session("s1")
        assert session["topic"] == "nas" and session["errors"] is None
        new = db.create_research_session("t", ["code"], {"code": "HTTP 503"})
        assert new["errors"] == {"code": "HTTP 503"}
    finally:
        db._conn.close()


# ─── Promotion window ─────────────────────────────────────────────


class _At(datetime):
    """The clock, moved by the test."""

    moment = datetime(2026, 12, 1, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.moment


def _hits_on(db, monkeypatch, days):
    monkeypatch.setattr(brain_module, "datetime", _At)
    monkeypatch.setattr(brain_module, "utcnow_iso", lambda: _At.moment.isoformat())
    for day in days:
        _At.moment = datetime(2026, 12, 1, tzinfo=UTC) + timedelta(days=day)
        db.record_subreddit_hit("Sub", "p")


def test_an_old_hit_does_not_block_a_later_promotion(db, monkeypatch):
    _hits_on(db, monkeypatch, [0, 20, 21, 22, 23])
    assert db.find_promotion_candidates("p") == []  # four in the window
    _hits_on(db, monkeypatch, [24])
    (candidate,) = db.find_promotion_candidates("p")
    assert candidate["hits"] == 6  # the digest shows every hit
    assert candidate["first_hit_at"].startswith("2026-12-01")


def test_hits_spread_over_months_are_no_reason_to_promote(db, monkeypatch):
    _hits_on(db, monkeypatch, range(0, 100, 10))
    assert db.find_promotion_candidates("p") == []


# ─── Append-only tables ───────────────────────────────────────────


def test_a_replace_cannot_rewrite_an_append_only_row(db):
    with db.lock:
        db.conn.execute(
            "INSERT INTO ledger_entries (entry_ts, effective_date, book, kind,"
            " amount_minor, counterparty, prev_hash, hash) VALUES"
            " ('t', '2026-12-01', 'main', 'income', 5000, 'acme', '', 'h')"
        )
        db.conn.execute(
            "INSERT INTO paper_events (entry_ts, track, rule_hash, bar_date, event,"
            " payload, prev_hash, hash) VALUES"
            " ('t', 'tr', 'r', '2026-12-01', 'mark', '{}', 'p', 'h')"
        )
        db.conn.commit()
        for table, column in (("ledger_entries", "note"), ("paper_events", "payload")):
            before = [tuple(r) for r in db.conn.execute(f"SELECT * FROM {table}")]
            columns = [r[1] for r in db.conn.execute(f"PRAGMA table_info({table})")]
            picked = ["'forged'" if c == column else c for c in columns]
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                db.conn.execute(
                    f"INSERT OR REPLACE INTO {table} SELECT {', '.join(picked)}"
                    f" FROM {table}"
                )
            db.conn.rollback()
            after = [tuple(r) for r in db.conn.execute(f"SELECT * FROM {table}")]
            assert before == after


def test_page_edits_keep_one_index_row_each(db):
    """The full-text triggers run once per page with recursive triggers on."""
    for text in ("one", "two", "three"):
        for i in range(50):
            db.upsert_page(f"p{i}", "Title", "note", f"{text} words")
    db.delete_page("p0")
    count = db._conn.execute("SELECT count(*) FROM pages_fts").fetchone()[0]
    assert count == 49
    assert db.search_keyword("one") == []
    assert len(db.search_keyword("three", limit=100)) == 49


# ─── Chunks and vectors ───────────────────────────────────────────


def test_a_page_edited_to_empty_keeps_no_chunk(db):
    db.upsert_page("a", "Title", "note", "text")
    db.upsert_page("a", "", "note", "")
    assert db.get_chunks("a") == []


def _pages(db, chunks_by_slug):
    """Store pages with the given number of chunks, one word each."""
    db.use_vector_table("vec_test_2", 2)
    db.chunk_max_words, db.chunk_overlap_words = 1, 0
    for slug, n in chunks_by_slug.items():
        db.upsert_page(slug, "T", "note", "\n\n".join(f"w{i}" for i in range(n - 1)))
        assert len(db.get_chunks(slug)) == n


def _embed(db, slug, angle):
    db.store_embeddings([(c["id"], [1.0, angle]) for c in db.get_chunks(slug)])


@pytest.mark.parametrize("long_chunks", [45, 500])
def test_one_long_page_does_not_hide_the_others(db, long_chunks):
    _pages(db, {"long": long_chunks, **{f"s{i}": 1 for i in range(5)}})
    _embed(db, "long", 0.0)
    for i in range(5):
        _embed(db, f"s{i}", 0.1 * (i + 1))
    want = ["long", "s0", "s1", "s2", "s3", "s4"]
    assert [r["slug"] for r in db.search_vector([1.0, 0.0], limit=10)] == want
    assert [r["slug"] for r in db.search_vector([1.0, 0.0], limit=3)] == want[:3]
    hybrid = db.search_hybrid("nomatch", [1.0, 0.0], limit=10)
    assert [r["slug"] for r in hybrid] == want


def test_vectors_of_rewritten_chunks_do_not_hide_other_pages(db):
    _pages(db, {"long": 45, "other": 1})
    _embed(db, "long", 0.0)
    _embed(db, "other", 0.5)
    db.upsert_page("long", "New", "note", "\n\n".join(f"n{i}" for i in range(44)))
    assert [r["slug"] for r in db.search_vector([1.0, 0.0], limit=10)] == ["other"]


def test_a_stored_chunk_can_be_stored_again(db):
    _pages(db, {"a": 1, "b": 1})
    a, b = db.get_chunks("a")[0]["id"], db.get_chunks("b")[0]["id"]
    db.store_embeddings([(a, [1.0, 0.0])])
    assert db.store_embeddings([(a, [1.0, 0.0]), (b, [1.0, 1.0]), (a, [0.0, 1.0])]) == 2
    assert db.embedding_count() == 2
    assert db.search_vector([0.0, 1.0], limit=1)[0]["slug"] == "a"


# ─── Alerts ───────────────────────────────────────────────────────


def test_a_caught_up_alert_does_not_prove_an_earlier_one_arrived(db):
    first = db.record_alert("watchdog", "stalled 40 min", False)
    second = db.record_alert("watchdog", "stalled 50 min", False)
    db.mark_caught_up([second])
    assert db.settle_superseded_alerts(("watchdog",)) == 0
    db.record_alert("watchdog", "back", True)
    assert db.settle_superseded_alerts(("watchdog",)) == 1
    assert [r["id"] for r in db.list_alerts() if r["caught_up_at"]] == [second, first]
