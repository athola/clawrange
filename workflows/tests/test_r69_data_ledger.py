"""Ledger fixes from the PR #69 review: a changed currency, impossible months
and malformed import rows."""

from __future__ import annotations

from datetime import date

import pytest

from ledger import service, store

TODAY = date(2026, 12, 1)
USD = service.LedgerConfig(("business",), "USD", 100000)
EUR = service.LedgerConfig(("business",), "EUR", 100000)


def _say(db, cfg, text):
    return service.handle(text, db=db, cfg=cfg, today=TODAY)


def test_old_entries_keep_their_currency_after_the_profile_changes(brain_db):
    _say(brain_db, USD, "add 100 income acme")
    _say(brain_db, EUR, "add 40 income acme")
    _say(brain_db, EUR, "add 5 expense acme")
    listed = _say(brain_db, EUR, "list").splitlines()
    assert "-EUR 5.00" in listed[0] and "+EUR 40.00" in listed[1]
    assert "+$100.00" in listed[2]
    assert _say(brain_db, EUR, "undo 1").startswith("Recorded #4 2026-12-01 -$100.00")


def test_totals_never_add_two_currencies(brain_db):
    _say(brain_db, USD, "add 100 income acme")
    _say(brain_db, EUR, "add 40 income acme")
    _say(brain_db, EUR, "hours 2 acme")
    assert _say(brain_db, EUR, "month").splitlines()[1:] == [
        "business EUR: income EUR 40.00, expense EUR 0.00, net EUR 40.00,"
        " hours 2, 2 entries",
        "business USD: income $100.00, expense $0.00, net $100.00, hours 0, 1 entries",
    ]


def test_one_old_currency_is_not_relabelled_in_totals(brain_db):
    _say(brain_db, USD, "add 100 income acme")
    assert "business: income $100.00" in _say(brain_db, EUR, "month")


@pytest.mark.parametrize("month", ["2026-13", "2026-00", "2026-99"])
def test_month_must_exist(brain_db, month):
    reply = _say(brain_db, USD, f"month {month}")
    assert "month must be YYYY-MM" in reply and "no entries" not in reply
    assert _say(brain_db, USD, "month 2026-12").endswith("no entries")


def _row(source_id, **extra):
    row = {"source_id": source_id, "kind": "income", "amount": "5"}
    row["effective_date"] = "2026-01-01"
    return {**row, "counterparty": "acme", **extra}


def test_import_reports_a_malformed_row_and_keeps_the_rest(brain_db):
    rows = [
        _row("1"),
        _row("2", effective_date=date(2026, 1, 1)),
        _row("3", note=7),
        _row("4", category=["x"]),
        "not a row",
        _row("5"),
    ]
    out = store.import_rows(
        brain_db, rows, source="bank", book="business", max_amount=10
    )
    assert out["inserted"] == 2
    assert [r["index"] for r in out["rejected"]] == [1, 2, 3, 4]
    assert all(r["reason"] for r in out["rejected"])


def test_import_records_the_statement_currency(brain_db):
    store.import_rows(
        brain_db,
        [_row("1")],
        source="bank",
        book="business",
        max_amount=10,
        currency="EUR",
    )
    assert store.get(brain_db, 1)["currency"] == "EUR"


@pytest.mark.parametrize("missing", [None, ""])
def test_import_rejects_a_row_without_a_date(brain_db, missing):
    """An unmapped date column must not file a statement under today."""
    out = store.import_rows(
        brain_db,
        [_row("1", effective_date=missing), _row("2")],
        source="bank",
        book="business",
        max_amount=10,
    )
    assert out["inserted"] == 1
    assert [r["index"] for r in out["rejected"]] == [0]
    assert "date" in out["rejected"][0]["reason"]


def test_the_profile_currency_leads_the_totals(brain_db):
    _say(brain_db, EUR, "add 40 income acme")
    _say(brain_db, USD, "add 100 income acme")
    lines = _say(brain_db, USD, "month").splitlines()[1:]
    assert [line.split(":")[0] for line in lines] == ["business USD", "business EUR"]


# ─── mistyped options ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "word"),
    [
        ("add 450 expense acme \u2014date 2026-11-30", "\u2014date"),
        ("add 450 expense acme \u2013date 2026-11-30", "\u2013date"),
        ("add 450 expense acme --date=2026-11-30", "--date=2026-11-30"),
        ("add 450 expense acme --category travel", "--category"),
        ("add 450 expense acme lunch --Cat travel", "--Cat"),
        ("add 450 expense acme --cat a --cat b", "--cat"),
        ("add 450 expense acme -date 2026-11-30", "-date"),
        ("hours 2 acme --cat dev", "--cat"),
        ("hours 2 acme --date=2026-11-30", "--date=2026-11-30"),
        ("add --date=2026-11-30", "--date=2026-11-30"),
    ],
)
def test_an_option_it_cannot_read_records_nothing(brain_db, text, word):
    reply = _say(brain_db, USD, text)
    assert reply.startswith("Not recorded:") and f"'{word}'" in reply
    assert store.list_recent(brain_db, limit=5) == []


@pytest.mark.parametrize(
    "note",
    [
        "lunch - client",
        "lunch \u2014 client",
        "lunch\u2014client",
        "follow-up on phase-2",
        "refund -5 of 10",
        "a -- b",
    ],
)
def test_a_note_may_hold_dashes(brain_db, note):
    assert _say(brain_db, USD, f"add 5 income acme {note}").startswith("Recorded")
    assert store.get(brain_db, 1)["note"] == note


@pytest.mark.parametrize(
    "words",
    [
        "--cat --category food",
        "--date --cat food",
        "\u2013\u2013date 2026-11-30",
        "-\u2014date 2026-11-30",
        "---date 2026-11-30",
        "\u2212\u2212date 2026-11-30",
    ],
)
def test_every_shape_of_a_mistyped_option_is_refused(brain_db, words):
    reply = _say(brain_db, USD, f"add 5 expense acme {words}")
    assert "cannot read option" in reply
    assert _say(brain_db, USD, "list").endswith("no entries")
