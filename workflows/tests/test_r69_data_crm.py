"""Connector and CRM fixes from the PR #69 review."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import httpx
import pytest

from connectors import run_connector
from connectors.base import NothingKept
from connectors.sources import http_csv
from connectors.transforms import leads_clean
from crm import query
from crm.sqlite_adapter import SQLiteCRM

MAPPING = {
    "Email": "email",
    "Name": "name",
    "Phone": "phone",
    "Status": "status",
    "Created": "created_at",
}
SPEC = {
    "id": "portal",
    "source": {"kind": "http_csv", "url": "https://p.test/x"},
    "transform": {
        "kind": "leads_clean",
        "mapping": MAPPING,
        "required": ["email"],
        "dedup_key": "email",
    },
    "sink": {"kind": "crm"},
}


@pytest.fixture
def crm(tmp_path):
    adapter = SQLiteCRM(str(tmp_path / "crm.db"))
    adapter.init()
    return adapter


def _csv_client(body: str) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, content=body.encode(), headers={"content-type": "text/csv"}
            )
        )
    )


def _counts(fetched: int, new: int = 0, changed: int = 0) -> dict:
    """The counts of a sync that kept every row and had none rejected."""
    return {
        "fetched": fetched,
        "kept": fetched,
        "written": new + changed,
        "new": new,
        "changed": changed,
        "rejected": 0,
    }


def _sync(crm, body: str) -> dict:
    return run_connector(SPEC, crm, http_client=_csv_client(body))


# ─── byte-order mark, and a sync that keeps nothing ─────────────────


def test_byte_order_mark_does_not_hide_the_first_column(crm):
    counts = _sync(crm, "\ufeffEmail,Name\na@x.test,A\nb@x.test,B\n")
    assert counts == _counts(2, new=2)


def test_html_after_a_byte_order_mark_is_still_not_csv():
    client = _csv_client("\ufeff<html><body>Login</body></html>")
    with pytest.raises(ValueError, match="CSV"):
        http_csv({"url": "https://p.test/x"}, client=client)


def test_sync_that_keeps_no_fetched_row_is_an_error(crm):
    with pytest.raises(ValueError, match="kept none of 2"):
        _sync(crm, "E-mail,Name\na@x.test,A\nb@x.test,B\n")
    assert _sync(crm, "Email,Name\n") == _counts(0)


# ─── what counts as written ─────────────────────────────────────────


def test_only_new_and_changed_leads_count_as_written(crm, monkeypatch):
    body = "Email,Name,Phone\na@x.test,A,1\nb@x.test,B,2\n"
    monkeypatch.setattr("crm.sqlite_adapter.utcnow_iso", lambda: "2026-01-01")
    assert _sync(crm, body) == _counts(2, new=2)
    monkeypatch.setattr("crm.sqlite_adapter.utcnow_iso", lambda: "2026-02-02")
    assert _sync(crm, body) == _counts(2)
    assert _sync(crm, "Email\nA@X.test\n") == _counts(1)  # nothing to compare
    assert {r["updated_at"] for r in crm.list("leads")} == {"2026-01-01"}
    body = body.replace("B,2", "B,3") + "c@x.test,C,4\n"
    assert _sync(crm, body) == _counts(3, new=1, changed=1)
    updated = {r["email"]: r["updated_at"] for r in crm.list("leads")}
    assert updated["a@x.test"] == "2026-01-01"
    assert updated["b@x.test"] == "2026-02-02"


def test_a_value_stored_as_another_type_is_not_a_change(crm):
    """The passthrough transform may hand over numbers; the column is text."""
    for expected in (1, 0):
        assert crm.upsert("leads", [{"email": "a@x.test", "phone": 5}], "email") == (
            expected
        )


# ─── export encoding ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("encoding", "ctype", "warns"),
    [
        ("cp1252", "text/csv", True),
        ("utf-8", "text/csv", False),
        ("latin-1", "text/csv; charset=latin-1", False),
    ],
)
def test_export_encoding(encoding, ctype, warns, caplog):
    content = "Email,Name\na@x.test,José Peña\n".encode(encoding)
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, content=content, headers={"content-type": ctype}
            )
        )
    )
    (row,) = http_csv({"url": "https://p.test/x"}, client=client)
    assert row["Name"] == "José Peña"
    assert ("cp1252" in caplog.text) is warns
    assert "Pe" not in caplog.text


# ─── blank cells ────────────────────────────────────────────────────


def test_blank_cells_do_not_erase_stored_details(crm):
    _sync(crm, "Email,Name,Phone,Status\na@x.test,A,555,qualified\n")
    _sync(crm, "Email,Name,Phone,Status\na@x.test,A2,, \n")
    (lead,) = crm.list("leads")
    assert (lead["name"], lead["phone"], lead["status"]) == ("A2", "555", "qualified")


def test_short_row_does_not_cancel_the_batch(crm):
    counts = _sync(crm, "Email,Name,Phone,Status\ngood@x.test,G,1,new\na@x.test,A\n")
    assert counts["written"] == 2
    assert {r["status"] for r in crm.list("leads")} == {"new"}


def test_upsert_itself_ignores_blank_values(crm):
    """The passthrough transform hands rows over as they are."""
    crm.upsert("leads", [{"email": "a@x.test", "phone": "555"}], "email")
    blank = {"email": "a@x.test", "phone": "", "status": None, "created_at": None}
    crm.upsert("leads", [blank], "email")
    (lead,) = crm.list("leads")
    assert (lead["phone"], lead["status"]) == ("555", "new")


def test_repeated_row_with_a_blank_cell_keeps_the_earlier_value(crm):
    _sync(crm, "Email,Name,Phone\na@x.test,Ann,555\nA@x.test,Ann B,\n")
    (lead,) = crm.list("leads")
    assert (lead["name"], lead["phone"]) == ("Ann B", "555")


def test_repeated_row_without_a_date_keeps_the_real_one(crm):
    _sync(crm, "Email,Created\na@x.test,2026-01-02\na@x.test,\n")
    (lead,) = crm.list("leads")
    assert lead["created_at"] == "2026-01-02T00:00:00+00:00"


# ─── a sync that stores nothing ─────────────────────────────────────


@pytest.mark.parametrize(
    "transform",
    [
        {"kind": "leads_clean", "mapping": {"Email": "e_mail", "Name": "name"}},
        {"kind": "passthrough"},
    ],
)
def test_sync_whose_rows_all_lack_the_upsert_key_is_an_error(crm, transform):
    client = _csv_client("Email,Name\na@x.test,A\nb@x.test,B\n")
    with pytest.raises(NothingKept, match="2 rows.*'email'") as err:
        run_connector({**SPEC, "transform": transform}, crm, http_client=client)
    assert "a@x.test" not in str(err.value)
    assert crm.list("leads") == []


def test_sync_that_only_meets_known_leads_is_not_an_error():
    """A CRM with no update endpoint rightly writes nothing then."""

    class AllKnown:
        def upsert(self, *args):
            return 0

    client = _csv_client("Email,Name\na@x.test,A\n,B\n")
    spec = {**SPEC, "transform": {"kind": "leads_clean", "mapping": MAPPING}}
    assert run_connector(spec, AllKnown(), http_client=client) == _counts(2)


# ─── created_at ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "iso"),
    [
        ("05/02/2026", "2026-05-02T00:00:00+00:00"),
        ("5/2/2026 9:14 PM", "2026-05-02T21:14:00+00:00"),
        ("05/02/2026 21:14:30", "2026-05-02T21:14:30+00:00"),
        ("2026-05-02", "2026-05-02T00:00:00+00:00"),
        ("2026-05-02 09:14:00", "2026-05-02T09:14:00+00:00"),
        ("2026-05-02T09:14:00Z", "2026-05-02T09:14:00+00:00"),
        ("2026-05-02T09:14:00-05:00", "2026-05-02T14:14:00+00:00"),
    ],
)
def test_created_at_is_stored_as_iso(raw, iso):
    (rec,) = leads_clean([{"email": "a@x.test", "created_at": raw}], {})
    assert rec["created_at"] == iso


def test_unreadable_created_at_rejects_the_row_and_is_logged(caplog):
    rows = [
        {"email": "a@x.test", "created_at": "25/12/2026"},
        {"email": "b@x.test", "created_at": "soon"},
        {"email": "d@x.test", "created_at": "9999-12-31T23:59:59-05:00"},
        {"email": "e@x.test", "created_at": "0001-01-01T00:00:00+01:00"},
        {"email": "c@x.test", "created_at": "05/02/2026"},
    ]
    assert [r["email"] for r in leads_clean(rows, {})] == ["c@x.test"]
    assert "4 rows" in caplog.text and "a@x.test" not in caplog.text


def test_us_dates_show_up_in_date_range_reports(crm):
    today = datetime.now(UTC).strftime("%m/%d/%Y")
    _sync(crm, f"Email,Created\na@x.test,{today}\n")
    template = {
        "params": {"window": {"type": "duration", "default": "7d"}},
        "sql": "SELECT COUNT(*) AS n FROM leads WHERE created_at >= :since",
    }
    assert query.run_query(crm, template, {}) == [{"n": 1}]


# ─── one lead per address, whatever the case ────────────────────────


def test_same_address_in_another_case_updates_the_lead(crm):
    _sync(crm, "Email,Name\nAnn@X.test,Ann\n")
    _sync(crm, "Email,Name\nann@x.test,Ann B\n")
    (lead,) = crm.list("leads")
    assert (lead["email"], lead["name"]) == ("Ann@X.test", "Ann B")


def test_stored_duplicates_are_left_alone_and_the_exact_one_is_updated(crm):
    conn = crm._rw()
    for email in ("Ann@X.test", "ann@x.test"):
        conn.execute(
            "INSERT INTO leads (name, email, created_at, updated_at)"
            " VALUES ('old', ?, '2026-01-01', '2026-01-01')",
            (email,),
        )
    conn.commit()
    crm.upsert("leads", [{"email": "ann@x.test", "name": "new"}], "email")
    assert {r["email"]: r["name"] for r in crm.list("leads")} == {
        "Ann@X.test": "old",
        "ann@x.test": "new",
    }
    crm.upsert("leads", [{"email": "ANN@x.test", "name": "third"}], "email")
    assert len(crm.list("leads")) == 2


# ─── read-only templates ────────────────────────────────────────────


def test_template_connection_itself_refuses_writes(crm):
    """mode=ro holds without the text guard and the authorizer in front."""
    conn = crm._ro()
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM leads")
    finally:
        conn.close()


@pytest.mark.parametrize("sql", ["SELECT nope FROM leads", "SELECT 1 AS n"])
def test_template_connection_is_always_closed(crm, monkeypatch, sql):
    opened = []
    real = crm._ro
    monkeypatch.setattr(crm, "_ro", lambda: opened.append(real()) or opened[-1])
    try:
        crm.run_template({"sql": sql}, {})
    except ValueError:
        pass
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")
