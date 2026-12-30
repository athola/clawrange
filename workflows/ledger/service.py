"""/ledger command: parse the arguments, call the store, render a reply.

Deterministic text only; nothing here reaches an LLM. The caller
(chat_commands) has already checked that the command is the whole
message and prefixes the reply with ``LEDGER_REPLY_MARKER``.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Any

from ledger import models, store
from ledger.models import LedgerError

logger = logging.getLogger("clawrange.ledger")

USAGE = """Ledger commands (each must be its own message):
/ledger add <amount> income|expense <alias> [note]
    options: --cat <category>  --date YYYY-MM-DD
/ledger hours <h> <alias> [--date YYYY-MM-DD] [note]
/ledger undo <id>      (records a reversal; entries are never edited)
/ledger list [n]
/ledger month [YYYY-MM]
/ledger verify
Use an alias for clients (acme, gig-01), never a real name."""

OWN_MESSAGE = "A /ledger command must be its own message; nothing was recorded."
NOT_CONFIGURED = "The ledger is not configured (no `ledger` block in the profile)."

_MONTH_RE = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])", re.ASCII)
_INT_RE = re.compile(r"\d{1,9}", re.ASCII)
# Dashes of any kind (phone keyboards turn "--" into a long one) before a word.
_OPTION_RE = re.compile(r"[-\u2010-\u2015\u2212]+[A-Za-z]")


@dataclass(frozen=True)
class LedgerConfig:
    books: tuple[str, ...]
    currency: str
    max_amount: int

    @property
    def book(self) -> str:
        """Chat entries go to the first book (``business`` in slice 1)."""
        return self.books[0]

    @classmethod
    def from_profile(cls, profile: Any) -> LedgerConfig | None:
        block = (getattr(profile, "raw", None) or {}).get("ledger")
        if not isinstance(block, dict):
            return None
        return cls(
            books=tuple(block.get("books") or ("business",)),
            currency=block.get("currency", "USD"),
            max_amount=int(block.get("max_amount", 100000)),
        )


def _pop_flag(tokens: list[str], flag: str) -> str | None:
    """Remove ``<flag> X`` from ``tokens`` and return X (or None)."""
    if flag not in tokens:
        return None
    i = tokens.index(flag)
    if i + 1 >= len(tokens):
        raise LedgerError(f"{flag} needs a value")
    value = tokens[i + 1]
    del tokens[i : i + 2]
    return value


def _pop_flags(tokens: list[str], *flags: str) -> list[str | None]:
    """The value of each flag, removed from ``tokens``. Any other word that
    looks like an option is refused: as note text it would leave a permanent
    entry with the wrong date or category."""
    values = [_pop_flag(tokens, flag) for flag in flags]
    for word in [*(v for v in values if v), *tokens]:
        if _OPTION_RE.match(word):
            raise LedgerError(
                f"cannot read option '{word}'; use {' or '.join(flags)} once,"
                " then a space and the value (in a note, put a space after a dash)"
            )
    return values


def _entry_line(row: dict[str, Any]) -> str:
    """One entry in the currency it was recorded in, whatever the profile
    says now."""
    rev = f" (reverses #{row['reverses_id']})" if row.get("reverses_id") else ""
    if row["kind"] == "hours":
        what = f"{row['qty']}h"
    else:
        sign = 1 if row["kind"] == "income" else -1
        if row.get("reverses_id"):
            sign = -sign
        what = ("+" if sign > 0 else "") + models.format_minor(
            sign * row["amount_minor"], currency=row["currency"]
        )
    cat = f" [{row['category']}]" if row.get("category") else ""
    return (
        f"#{row['id']} {row['effective_date']} {what} {row['counterparty']}{cat}{rev}"
    )


def totals_lines(totals: dict[str, dict], currency: str) -> list[str]:
    """One line per ``models.aggregate`` total, each in its own currency; the
    profile's current ``currency`` comes first."""
    if not totals:
        return ["no entries"]

    def money(total: dict, key: str) -> str:
        return models.format_minor(total[key], currency=total["currency"])

    ordered = sorted(
        totals.items(), key=lambda kv: (kv[1]["currency"] != currency, kv[0])
    )
    return [
        f"{name}: income {money(t, 'income_minor')},"
        f" expense {money(t, 'expense_minor')},"
        f" net {money(t, 'net_minor')}, hours {t['hours']},"
        f" {t['entries']} entries"
        for name, t in ordered
    ]


def _add(db, cfg: LedgerConfig, tokens: list[str], today: date) -> str:
    when, category = _pop_flags(tokens, "--date", "--cat")
    if len(tokens) < 3:
        return USAGE
    amount, kind, alias, *rest = tokens
    if kind not in models.MONEY_KINDS:
        raise LedgerError("the second word must be income or expense")
    note = " ".join(rest) or None
    result = store.insert(
        db,
        effective_date=models.parse_effective_date(when, today=today),
        book=cfg.book,
        kind=kind,
        amount_minor=models.parse_amount(amount, max_amount=cfg.max_amount),
        currency=cfg.currency,
        counterparty=models.check_alias(alias),
        category=models.check_category(category),
        note=models.check_note(note),
    )
    return "Recorded " + _entry_line(store.get(db, result["id"]) or {})


def _hours(db, cfg: LedgerConfig, tokens: list[str], today: date) -> str:
    (when,) = _pop_flags(tokens, "--date")
    if len(tokens) < 2:
        return USAGE
    qty, alias, *rest = tokens
    result = store.insert(
        db,
        effective_date=models.parse_effective_date(when, today=today),
        book=cfg.book,
        kind="hours",
        amount_minor=0,
        currency=cfg.currency,
        qty=models.parse_hours(qty),
        counterparty=models.check_alias(alias),
        note=models.check_note(" ".join(rest) or None),
    )
    return "Recorded " + _entry_line(store.get(db, result["id"]) or {})


def handle(args: str, *, db: Any, cfg: LedgerConfig | None, today: date) -> str:
    """Reply text for ``/ledger <args>``. Never raises for bad input."""
    if cfg is None:
        return NOT_CONFIGURED
    tokens = args.split()
    if not tokens:
        return USAGE
    verb, rest = tokens[0].lower(), tokens[1:]
    try:
        if verb == "add":
            return _add(db, cfg, rest, today)
        if verb == "hours":
            return _hours(db, cfg, rest, today)
        # Replies show ids as #12, so that form is accepted back.
        entry = rest[0].removeprefix("#") if len(rest) == 1 else ""
        if verb == "undo" and _INT_RE.fullmatch(entry):
            result = store.reverse(db, int(entry), today=today)
            row = store.get(db, result["id"]) or {}
            return "Recorded " + _entry_line(row)
        if verb == "list" and len(rest) <= 1:
            n = int(rest[0]) if rest and _INT_RE.fullmatch(rest[0]) else 10
            rows = store.list_recent(db, limit=max(1, min(n, 50)))
            return "\n".join(_entry_line(r) for r in rows) or "no entries"
        if verb == "month" and len(rest) <= 1:
            month = rest[0] if rest else today.strftime("%Y-%m")
            if not _MONTH_RE.fullmatch(month):
                raise LedgerError("month must be YYYY-MM")
            lines = totals_lines(store.month_totals(db, month), cfg.currency)
            return "\n".join([f"Ledger {month}:", *lines])
        if verb == "verify" and not rest:
            v = store.verify_chain(db)
            if v["ok"]:
                return f"Chain ok: {v['checked']} entries verified."
            return (
                f"Chain BROKEN at entry #{v['first_bad_id']} "
                f"({v['checked']} verified before it). Restore from backup."
            )
    except LedgerError as exc:
        return f"Not recorded: {exc}"
    except sqlite3.Error:
        logger.exception("ledger %s failed", verb)
        return "Ledger store error; see the workflows logs. Nothing was recorded."
    return USAGE
