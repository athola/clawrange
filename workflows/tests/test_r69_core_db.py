"""Brain database: failed writes, graph search, keyword search errors."""

import sqlite3

import pytest

# ─── Failed writes ────────────────────────────────────────────────


def _writable_by_others(db) -> bool:
    other = sqlite3.connect(db._db_path, timeout=0.1)
    try:
        other.execute("CREATE TABLE IF NOT EXISTS probe (a)")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        other.close()


def test_failed_write_closes_its_transaction(db):
    db.upsert_schedule("a", "morning", "custom_scan", "0 9 * * *")
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_schedule("b", "morning", "custom_scan", "0 9 * * *")
    assert not db._conn.in_transaction
    assert _writable_by_others(db)


def test_half_done_write_is_not_committed_by_the_next_method(db, monkeypatch):
    """add_research_finding writes two rows; the second one failing must
    take the first with it."""
    session = db.create_research_session("t", ["code"])
    db._conn.execute(
        "CREATE TRIGGER boom BEFORE UPDATE ON research_sessions"
        " BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        db.add_research_finding(session["id"], "s", "code", "t", "u", 1.0, "x")
    db.create_task("next write commits")
    assert db.get_research_session(session["id"])["findings"] == []


def test_nested_failure_leaves_the_callers_transaction_to_the_caller(db):
    """A holder of db.lock with its own open transaction decides its fate."""
    with db.lock:
        db.conn.execute(
            "INSERT INTO source_marks (name, value, updated_at) VALUES ('m','1','x')"
        )
        with pytest.raises(ValueError):
            db.claim_task("missing")
        assert db.conn.in_transaction
        db.conn.commit()
    assert db.get_mark("m") == "1"


def test_duplicate_link_leaves_no_transaction_open(db):
    db.upsert_page("a", "A", "note")
    db.upsert_page("b", "B", "note")
    first = db.add_link("a", "b")
    assert db.add_link("a", "b") == first
    assert not db._conn.in_transaction


def test_link_to_a_missing_page_says_so(db):
    db.upsert_page("a", "A", "note")
    with pytest.raises(sqlite3.IntegrityError):
        db.add_link("a", "gone")


def test_failed_tag_update_keeps_the_old_tags(db):
    db.upsert_page("a", "A", "note")
    db.set_tags("a", ["old"])
    db._conn.execute(
        "CREATE TRIGGER boom BEFORE INSERT ON page_tags"
        " BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        db.set_tags("a", ["new"])
    assert db.get_tags("a") == ["old"]


def test_page_and_its_chunks_are_saved_together(db):
    """Saved without its chunks, the page would never get them: the same
    text saved again is skipped as unchanged."""
    db._conn.execute(
        "CREATE TRIGGER boom BEFORE INSERT ON content_chunks"
        " BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_page("a", "A", "note", "text")
    assert db.get_page("a") is None
    db._conn.execute("DROP TRIGGER boom")
    db.upsert_page("a", "A", "note", "text")
    assert db.get_chunks("a")


# ─── Ids before names ─────────────────────────────────────────────


def test_schedule_id_wins_over_another_schedules_name(db):
    db.upsert_schedule("aaa", "zzz", "custom_scan", "0 9 * * *")
    db.upsert_schedule("zzz", "other", "custom_scan", "0 9 * * *")
    # SQLite happens to try the id's index first. Without the indexes the rows
    # come in insertion order, so only the query itself can put the id first.
    db._conn.executescript("""
        CREATE TABLE plain AS SELECT * FROM schedules;
        DROP TABLE schedules;
        ALTER TABLE plain RENAME TO schedules;
    """)
    assert db.get_schedule("zzz")["id"] == "zzz"
    assert db.get_schedule("other")["id"] == "zzz"


# ─── Page type ────────────────────────────────────────────────────


def test_changing_only_the_page_type_is_saved(db):
    before = db.upsert_page("a", "A", "note", "body")
    after = db.upsert_page("a", "A", "client", "body")
    assert after["page_type"] == "client"
    assert after["updated_at"] >= before["updated_at"]
    assert len(db.get_page_versions("a")) == 1  # the text did not change
    assert [h["page_type"] for h in db.search_keyword("body")] == ["client"]


# ─── Keyword search ───────────────────────────────────────────────


def test_keyword_search_reports_a_broken_index(db):
    db.upsert_page("a", "A", "note", "body")
    db._conn.execute("DROP TABLE pages_fts")
    with pytest.raises(sqlite3.OperationalError, match="pages_fts"):
        db.search_keyword("body")


@pytest.mark.parametrize("error", ["database is locked", "disk I/O error"])
def test_keyword_search_raises_database_errors(db, error):
    class Broken:
        in_transaction = False

        def execute(self, *a):
            raise sqlite3.OperationalError(error)

    db._conn = Broken()
    with pytest.raises(sqlite3.OperationalError, match=error):
        db.search_keyword("body")


# ─── Graph search ─────────────────────────────────────────────────


def _star(db, leaves):
    db.upsert_page("hub", "Hub", "note")
    for i in range(leaves):
        db.upsert_page(f"s{i:03}", "S", "note")
        db.add_link("hub", f"s{i:03}")


@pytest.mark.parametrize("depth", [2, 5])
def test_graph_lists_each_page_once(db, depth):
    _star(db, 30)
    nodes = db.traverse_graph("hub", depth)
    assert [n["slug"] for n in nodes] == [f"s{i:03}" for i in range(30)]
    assert {n["depth"] for n in nodes} == {1}


def test_graph_gives_the_shortest_path_both_ways_round_a_loop(db):
    for slug in "abcd":
        db.upsert_page(slug, slug.upper(), "note")
    db.add_link("a", "b")
    db.add_link("c", "b")
    db.add_link("c", "d")
    db.add_link("d", "a")
    db.add_link("a", "a")
    assert db.traverse_graph("a", 5) == [
        {"slug": "b", "title": "B", "page_type": "note", "depth": 1, "path": "a -> b"},
        {"slug": "d", "title": "D", "page_type": "note", "depth": 1, "path": "a -> d"},
        {
            "slug": "c",
            "title": "C",
            "page_type": "note",
            "depth": 2,
            "path": "a -> b -> c",
        },
    ]


def test_graph_link_type_holds_on_every_hop(db):
    for slug in "abc":
        db.upsert_page(slug, slug, "note")
    db.add_link("a", "b", "knows")
    db.add_link("b", "c", "related_to")
    assert [n["slug"] for n in db.traverse_graph("a", 3, "knows")] == ["b"]


def test_graph_stops_at_the_cap_and_the_route_says_so(client, brain_db, monkeypatch):
    _star(brain_db, 5)
    body = client.get("/brain/pages/hub/graph").json()
    assert (body["total"], body["truncated"]) == (5, False)
    monkeypatch.setattr("brain_db.MAX_GRAPH_NODES", 3)
    body = client.get("/brain/pages/hub/graph").json()
    assert [n["slug"] for n in body["nodes"]] == ["s000", "s001", "s002"]
    assert body["truncated"] is True


# ─── Page list limits ─────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/brain/pages", "/brain/pages/a/timeline"])
def test_a_limit_below_one_is_refused(client, brain_db, path):
    """SQLite reads LIMIT -1 as no limit."""
    brain_db.upsert_page("a", "A", "note")
    assert client.get(path, params={"limit": -1}).status_code == 422
    assert client.get(path, params={"limit": 200}).status_code == 200
