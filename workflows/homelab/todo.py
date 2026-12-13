"""To-do lists reachable from chat: ``/todo <text>`` and ``/shop <text>``.

Pure: no network. Which Home Assistant ``todo.*`` entity each chat word
writes to comes from the operator-private ``local_file`` (``todo_lists``).
Adding an item needs no confirmation code: it only appends text to a list,
which anyone can undo in Home Assistant.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from .parse import safe_label

# Chat word -> label used in replies. The words are fixed so the chat
# parser can match them exactly; the profile only picks the entity.
LIST_LABELS = {"todo": "Todo", "shop": "Shopping"}
ITEM_MAX = 200
ITEMS_MAX = 15  # per message, so one paste cannot flood a list
SHOWN_MAX = 30

_TODO_ENTITY = re.compile(r"todo\.[a-z0-9_]+")
# Leading list markers from a paste. "-", "*", "1." and "2)" also start
# ordinary text ("-18C bags", "1.5 l milk"), so those need a space after them.
_BULLET = re.compile(r"^(?:[•◦▪‣●○·]\s*|(?:[-*]|\d{1,3}[.)])(?:\s+|$))")
_OPEN_BOX = re.compile(r"^(?:☐|\[ \])\s*")
_DONE_MARK = re.compile(r"^(?:[✓✔☑]|\[[xX]\])")


def parse_todo_lists(raw: Any) -> tuple[tuple[str, str], ...]:
    """Validate ``todo_lists``: {word: todo entity id}. Raises ValueError."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ValueError("todo_lists must be a mapping of list word to entity id")
    unknown = set(map(str, raw)) - set(LIST_LABELS)
    if unknown:
        raise ValueError(
            f"todo_lists has unknown list words (known: {sorted(LIST_LABELS)})"
        )
    for value in raw.values():
        if not isinstance(value, str) or not _TODO_ENTITY.fullmatch(value):
            raise ValueError("todo_lists values must each be one todo entity id")
    return tuple(sorted(raw.items()))


def clean_item(raw: str) -> str | None:
    """The item text to store, or None when it is empty or too long.

    Control characters are dropped and whitespace runs collapse to one space,
    so a pasted line cannot smuggle a newline or a zero-width mark into the
    list.
    """
    kept = "".join(
        ch for ch in raw if ch.isspace() or not unicodedata.category(ch).startswith("C")
    )
    text = " ".join(kept.split())
    if not text or len(text) > ITEM_MAX:
        return None
    return text


def split_items(word: str, text: str) -> list[str]:
    """Turn one chat message into the raw item texts to add.

    ``word`` is the list ("todo" or "shop"); ``text`` is everything after it.
    Each returned string still goes through ``clean_item``.
    """
    return split_items_counted(word, text)[0]


def split_items_counted(word: str, text: str) -> tuple[list[str], int]:
    """``split_items`` plus how many lines it left out (ticked or a fence).

    The count lets the reply say so, rather than dropping lines unseen.
    """
    # One item per line, so a list pasted below /todo works. Within a line,
    # /shop splits on "," and ";" (shopping items rarely hold a comma); a
    # todo often does ("call mum, ask about Sunday"), so /todo splits on ";".
    sep = r"[,;]" if word == "shop" else ";"
    items: list[str] = []
    skipped = 0
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("```"):
            skipped += 1  # a pasted code fence
            continue
        # "- [x] done": the box comes after the bullet.
        line = _BULLET.sub("", line)
        if _DONE_MARK.match(line):
            skipped += 1  # a checklist item already done
            continue
        line = _OPEN_BOX.sub("", line)
        items += [p.strip() for p in re.split(sep, line) if p.strip()]
    return items, skipped


def render_items(label: str, items: list[str]) -> str:
    """One list for Telegram. Item text is attacker-chosen: always escaped."""
    if not items:
        return f"{label}: nothing open."
    lines = [f"{label} ({len(items)} open)"]
    lines += [f"• {safe_label(item, 80)}" for item in items[:SHOWN_MAX]]
    if len(items) > SHOWN_MAX:
        lines.append(f"… and {len(items) - SHOWN_MAX} more in Home Assistant")
    return "\n".join(lines)
