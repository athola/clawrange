"""Pure ledger core: parsing, validation, hashing and aggregation (TR-022)."""

from datetime import date

import pytest

from ledger import models
from ledger.models import LedgerError


@pytest.mark.parametrize(
    ("text", "minor"),
    [
        ("450", 45000),
        ("450.5", 45050),
        ("$1,200.25", 120025),
        ("0.01", 1),
        ("$7", 700),
    ],
)
def test_parse_amount_to_minor_units(text, minor):
    assert models.parse_amount(text, max_amount=100000) == minor


@pytest.mark.parametrize(
    "text",
    ["1.234", "-5", "nan", "inf", "", "abc", "1e3", "0", "1,2,3.4.5", "$", "١٢"]
    + ["9" * 5000, "1" + ",000" * 2000],  # past Python's own limit for int()
)
def test_parse_amount_rejects(text):
    with pytest.raises(LedgerError):
        models.parse_amount(text, max_amount=100000)


def test_parse_amount_rejects_over_cap():
    with pytest.raises(LedgerError, match="above"):
        models.parse_amount("100000.01", max_amount=100000)
    assert models.parse_amount("100000", max_amount=100000) == 10000000


@pytest.mark.parametrize(
    ("text", "qty"), [("6", "6"), ("1.5", "1.5"), ("0.25", "0.25")]
)
def test_parse_hours(text, qty):
    assert models.parse_hours(text) == qty


@pytest.mark.parametrize("text", ["0", "-1", "24.5", "1.234", "x", "1e1"])
def test_parse_hours_rejects(text):
    with pytest.raises(LedgerError):
        models.parse_hours(text)


@pytest.mark.parametrize("alias", ["acme", "gig-01", "a"])
def test_alias_ok(alias):
    assert models.check_alias(alias) == alias


@pytest.mark.parametrize("alias", ["", "Acme Corp", "a@b.com", "x" * 33, "ünï"])
def test_alias_rejects(alias):
    with pytest.raises(LedgerError):
        models.check_alias(alias)


def test_note_rejects_control_chars_and_length():
    assert models.check_note("first invoice") == "first invoice"
    assert models.check_note("") is None
    with pytest.raises(LedgerError):
        models.check_note("a\x07b")
    with pytest.raises(LedgerError):
        models.check_note("x" * 121)


def test_effective_date_rules():
    today = date(2026, 11, 29)
    assert models.parse_effective_date(None, today=today) == "2026-11-29"
    assert models.parse_effective_date("2026-01-02", today=today) == "2026-01-02"
    assert models.parse_effective_date("2026-11-30", today=today) == "2026-11-30"
    with pytest.raises(LedgerError, match="future"):
        models.parse_effective_date("2026-12-01", today=today)
    with pytest.raises(LedgerError):
        models.parse_effective_date("2026-13-01", today=today)


def _row(**over):
    base = {
        "entry_ts": "2026-11-29T00:00:00+00:00",
        "effective_date": "2026-11-29",
        "book": "business",
        "kind": "income",
        "amount_minor": 45000,
        "currency": "USD",
        "qty": None,
        "counterparty": "acme",
        "category": None,
        "note": None,
        "source": "chat",
        "source_id": None,
        "reverses_id": None,
    }
    base.update(over)
    return base


def test_chain_hash_is_deterministic_and_covers_prev():
    a = models.chain_hash(_row(), prev_hash="")
    assert a == models.chain_hash(_row(), prev_hash="")
    assert a != models.chain_hash(_row(), prev_hash="0" * 64)
    assert a != models.chain_hash(_row(amount_minor=45001), prev_hash="")
    assert len(a) == 64


def test_aggregate_nets_reversals_per_book():
    entries = [
        {"id": 1, **_row(kind="income", amount_minor=45000)},
        {"id": 2, **_row(kind="expense", amount_minor=1000)},
        {"id": 3, **_row(kind="hours", amount_minor=0, qty="6")},
        {"id": 4, **_row(kind="income", amount_minor=500)},
        # A reversal copies the original's kind and amount and points back
        # at it, so totals net out even when the original is outside the
        # window being aggregated.
        {"id": 5, **_row(kind="income", amount_minor=500, reverses_id=4)},
        {"id": 6, **_row(kind="hours", amount_minor=0, qty="6", reverses_id=3)},
    ]
    agg = models.aggregate(entries)
    biz = agg["business"]
    assert biz["income_minor"] == 45000
    assert biz["expense_minor"] == 1000
    assert biz["net_minor"] == 44000
    assert biz["hours"] == "0"
    assert biz["entries"] == 6


def test_format_minor():
    assert models.format_minor(45050) == "$450.50"
    assert models.format_minor(-1000) == "-$10.00"
    assert models.format_minor(5, currency="EUR") == "EUR 0.05"
