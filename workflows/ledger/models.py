"""Pure ledger core: parse and validate entry fields, chain row hashes,
aggregate totals. No I/O (the store and service are the shell).

Money is integer minor units (cents) and never a float. Amounts are
non-negative and the sign comes from ``kind``. A reversal keeps the
original's kind, amount and qty, and sets ``reverses_id``, so it
subtracts even when the original falls outside the aggregated window.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

KINDS = ("income", "expense", "hours")
MONEY_KINDS = ("income", "expense")
MAX_HOURS = Decimal(24)
NOTE_MAX = 120

# Fields hashed into the chain, in this order. ``id`` is left out: it is
# assigned by SQLite after the hash is computed.
CANONICAL_FIELDS = (
    "entry_ts",
    "effective_date",
    "book",
    "kind",
    "amount_minor",
    "currency",
    "qty",
    "counterparty",
    "category",
    "note",
    "source",
    "source_id",
    "reverses_id",
)

# ASCII only: Unicode digits and look-alike letters must not parse. Bounded:
# int() raises on thousands of digits.
_AMOUNT_RE = re.compile(
    r"\$?(\d{1,3}(?:,\d{3}){1,4}|\d{1,12})(?:\.(\d{1,2}))?", re.ASCII
)
_HOURS_RE = re.compile(r"\d{1,2}(?:\.\d{1,2})?", re.ASCII)
_SLUG_RE = re.compile(r"[a-z0-9-]{1,32}", re.ASCII)
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


class LedgerError(ValueError):
    """A value the ledger refuses; the message is safe to show the operator."""


def parse_amount(text: str, *, max_amount: int) -> int:
    """``"$1,200.25"`` -> 120025. Rejects zero, signs, exponents and more
    than two decimals."""
    m = _AMOUNT_RE.fullmatch(text.strip())
    if not m:
        raise LedgerError(f"amount '{text}' is not like 450 or 1,200.25")
    whole = int(m.group(1).replace(",", ""))
    cents = int((m.group(2) or "0").ljust(2, "0"))
    minor = whole * 100 + cents
    if minor == 0:
        raise LedgerError("amount must be above zero")
    if minor > max_amount * 100:
        raise LedgerError(f"amount is above the {max_amount} cap")
    return minor


def _qty_text(value: Decimal) -> str:
    """Decimal as plain text without exponent or trailing zeros."""
    if value == value.to_integral_value():
        return str(int(value))
    return format(value.normalize(), "f")


def parse_hours(text: str) -> str:
    """``"1.50"`` -> ``"1.5"``. Above 0, at most 24, at most 2 decimals."""
    t = text.strip()
    if not _HOURS_RE.fullmatch(t):
        raise LedgerError(f"hours '{text}' is not like 6 or 1.5")
    value = Decimal(t)
    if value <= 0 or value > MAX_HOURS:
        raise LedgerError("hours must be above 0 and at most 24")
    return _qty_text(value)


def check_alias(text: str) -> str:
    """Counterparty alias: lowercase letters, digits and dashes, 1-32."""
    if not _SLUG_RE.fullmatch(text):
        raise LedgerError(
            f"alias '{text}' must be 1-32 of a-z, 0-9 or '-' (use an alias,"
            " not a real name)"
        )
    return text


def check_category(text: str | None) -> str | None:
    if text is None or text == "":
        return None
    if not _SLUG_RE.fullmatch(text):
        raise LedgerError(f"category '{text}' must be 1-32 of a-z, 0-9 or '-'")
    return text


def check_note(text: str | None) -> str | None:
    if not text:
        return None
    if len(text) > NOTE_MAX:
        raise LedgerError(f"note is longer than {NOTE_MAX} characters")
    if not text.isprintable():
        raise LedgerError("note contains control characters")
    return text


def parse_effective_date(text: str | None, *, today: date) -> str:
    """``YYYY-MM-DD``; defaults to today. Back-dating is fine (entry_ts
    keeps the recording time); more than a day ahead is refused."""
    if text is None:
        return today.isoformat()
    if not _DATE_RE.fullmatch(text):
        raise LedgerError(f"date '{text}' is not YYYY-MM-DD")
    try:
        value = date.fromisoformat(text)
    except ValueError as exc:
        raise LedgerError(f"date '{text}' is not a real date") from exc
    if value > today + timedelta(days=1):
        raise LedgerError("date is in the future")
    return value.isoformat()


def canonical(row: Mapping[str, Any]) -> str:
    """Stable JSON of the hashed fields."""
    return json.dumps(
        [row.get(f) for f in CANONICAL_FIELDS], separators=(",", ":"), sort_keys=True
    )


def chain_hash(row: Mapping[str, Any], *, prev_hash: str) -> str:
    """SHA-256 over the previous row's hash and this row's canonical form."""
    return hashlib.sha256(f"{prev_hash}\n{canonical(row)}".encode()).hexdigest()


def aggregate(entries: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Totals with reversals subtracted, never adding two currencies.

    Keyed by book, or by ``"<book> <currency>"`` for a book whose entries
    use more than one. Hours are decimal text.
    """
    rows = list(entries)
    used: dict[str, set[str]] = {}
    for e in rows:
        used.setdefault(e["book"], set()).add(e["currency"])
    out: dict[str, dict[str, Any]] = {}
    hours: dict[str, Decimal] = {}
    for e in rows:
        name, currency = e["book"], e["currency"]
        if len(used[name]) > 1:
            name = f"{name} {currency}"
        book = out.setdefault(
            name,
            {
                "currency": currency,
                "income_minor": 0,
                "expense_minor": 0,
                "net_minor": 0,
                "entries": 0,
            },
        )
        sign = -1 if e.get("reverses_id") is not None else 1
        book["entries"] += 1
        if e["kind"] == "income":
            book["income_minor"] += sign * int(e["amount_minor"])
        elif e["kind"] == "expense":
            book["expense_minor"] += sign * int(e["amount_minor"])
        elif e["kind"] == "hours" and e.get("qty"):
            hours[name] = hours.get(name, Decimal(0)) + sign * Decimal(e["qty"])
    for name, book in out.items():
        book["net_minor"] = book["income_minor"] - book["expense_minor"]
        book["hours"] = _qty_text(hours.get(name, Decimal(0)))
    return out


def format_minor(minor: int, *, currency: str = "USD") -> str:
    """45050 -> ``$450.50``; other currencies get a code prefix."""
    sign = "-" if minor < 0 else ""
    whole, cents = divmod(abs(minor), 100)
    body = f"{whole:,}.{cents:02d}"
    return f"{sign}${body}" if currency == "USD" else f"{sign}{currency} {body}"


__all__ = [
    "CANONICAL_FIELDS",
    "KINDS",
    "MONEY_KINDS",
    "LedgerError",
    "aggregate",
    "canonical",
    "chain_hash",
    "check_alias",
    "check_category",
    "check_note",
    "format_minor",
    "parse_amount",
    "parse_effective_date",
    "parse_hours",
]
