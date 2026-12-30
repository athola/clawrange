"""What OpenClaw writes around a chat message, and how to take it off.

OpenClaw puts context in front of the user's text: metadata as JSON, recent
messages as lines, and for a Telegram reply the message replied to. When it
shortens a session it sends the whole conversation as one user message. All
of it can repeat replies that must never reach a model (TR-022).

Pure: the caller says what is private. The formats are those of OpenClaw
2026.11.6, held in ``tests/fixtures/openclaw``; compare on every upgrade.
"""

import json
import re
from collections.abc import Callable, Iterable

# "<label> (untrusted metadata):", or since 2026.11 "<label>: ⟦openclaw:ctx⟧",
# with a timestamp envelope or anything else in front on the same line.
_TAG = r":[ \t]*⟦openclaw:[a-z_-]+⟧"
_LABEL = rf"^[^\n]*(?:\(untrusted[^()\n]*\)\s*:|{_TAG})"
# A block ends at a fence on its own line: JSON has no raw newline inside a
# string, so quoted text cannot fake one. The possessive quantifiers keep a
# long run of blanks or lines from being tried every way.
_JSON = rf"{_LABEL}\s*```json\s*(?:\{{|\[).*?[\]}}][ \t\r]*\n[ \t]*```\s*+"
# One message per line, up to a blank line.
_LINES = (
    rf"^[^\n]*{_TAG}[ \t\r]*\n(?!\s*```)"
    r"(?:[^\S\n]*[^\s][^\n]*(?:\n|\Z))++\s*+"
)
_QUOTE = r'^\[Replying to: ("(?:[^"\\\n]|\\.)*+")\]'
_CURRENT = rf"^Current message:[ \t\r]*\n{_QUOTE}[ \t]*(?:\n#[^\s:]+:)?\s*+"

_FLAGS = re.DOTALL | re.IGNORECASE | re.MULTILINE
_JSON_RE = re.compile(_JSON, _FLAGS)
_LINES_RE = re.compile(_LINES, _FLAGS)
_QUOTE_RE = re.compile(_QUOTE, _FLAGS)
_LEADING_RE = re.compile(rf"\A\s*+(?:{_JSON}|{_LINES}|{_CURRENT})+", _FLAGS)

# Since 2026.8 the text itself starts with "[Sun 2026-11-15 22:21 UTC] ".
_TIMESTAMP_ENVELOPE_RE = re.compile(
    r"^\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d{2}-\d{2} \d{2}:\d{2}"
    r"(?::\d{2})? [A-Za-z0-9_+/:-]+\]\s*"
)
# OpenClaw 2026.11.5+ automation jobs (the heartbeat among them) prefix the
# job message with "[cron:<job-id> <job-name>] ". Without stripping it the
# heartbeat marker never leads and heartbeats reach the model unintercepted.
_AUTOMATION_TAG_RE = re.compile(r"^\[cron:[^\s\]]+(?: [^\]\n]*)?\]\s*")
# First turn of a fresh session: "\n\nRuntime: agent=<id> | session=... | ...".
# Any agent id matches.
_RUNTIME_LINE_RE = re.compile(r"\n\s*runtime: agent=[^\n]*\s*$", re.IGNORECASE)

# A line of a message window: "#41 2026-12-30 02:50:01 UTC [reply target] bot: …"
_LINE_HEAD_RE = re.compile(r"^[^\n]*?: ")

_SUMMARY_OPEN, _SUMMARY_CLOSE = "<conversation>\n", "\n</conversation>"
_ENTRY_RE = re.compile(
    r"(?:\A|\n\n)(?=\[(?:User|Assistant|Tool result)[^\]\n]*\]: )", re.IGNORECASE
)

HIDDEN = "[Replying to: a private reply, not shown]"
# Shorter text than this proves nothing when found inside a private reply.
_MIN_MATCH = 8

Private = Callable[[str], bool]


def strip(text: str) -> str:
    """What the user typed: ``text`` without anything OpenClaw put around it.

    The only place that decides this, so a command is known as one wherever
    it stands: as the current message, in the history or in a summary."""
    text = _LEADING_RE.sub("", text, count=1).strip()
    text = _RUNTIME_LINE_RE.sub("", text)
    text = _TIMESTAMP_ENVELOPE_RE.sub("", text)
    return _AUTOMATION_TAG_RE.sub("", text).strip()


def fold(text: str) -> str:
    """Letters and digits only: Telegram quotes a reply without its Markdown
    and with its line breaks gone."""
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def is_summary(text: str) -> bool:
    """A session OpenClaw asks to be summarized: nothing in it is a command."""
    return _summary_span(text) is not None


def summary_entries(text: str) -> list[tuple[str, str]]:
    """The (label, text) turns of a session OpenClaw asks to be summarized."""
    if (span := _summary_span(text)) is None:
        return []
    return [_split_entry(entry) for entry in _ENTRY_RE.split(text[slice(*span)])]


def without_private(text: str, private: Private, secrets: Iterable[str]) -> str:
    """``text`` without the private messages its context repeats.

    ``private`` knows a private message by its own text; ``secrets`` are the
    private messages of the same request, which give away a quoted part that
    has no marker. A part quoted after its message has left the request
    cannot be recognized.
    """
    folded = [fold(secret) for secret in secrets]

    def hidden(body: str, shortest: int = _MIN_MATCH) -> bool:
        part = fold(body)
        return (
            private(body)
            or private(strip(body))
            or (len(part) >= shortest and any(part in secret for secret in folded))
        )

    if span := _summary_span(text):
        start, end = span
        kept = [
            f"{label}{_scrub(body, hidden)}"
            for label, body in summary_entries(text)
            if not private(strip(body))
        ]
        return text[:start] + "\n\n".join(kept) + text[end:]
    return _scrub(text, hidden)


def _scrub(text: str, hidden: Callable[..., bool]) -> str:
    """Wherever it stands: OpenClaw also joins queued messages into one."""

    def block(m: re.Match) -> str:
        return "" if any(map(hidden, _strings(m.group()))) else m.group()

    def lines(m: re.Match) -> str:
        label, *rest = re.findall(r"[^\n]*\n|[^\n]+", m.group())
        kept = [
            line
            for line in rest
            if not (hidden(line) or hidden(_LINE_HEAD_RE.sub("", line, count=1)))
        ]
        return label + "".join(kept) if any(map(str.strip, kept)) else ""

    def quote(m: re.Match) -> str:
        return HIDDEN if hidden(_loads(m.group(1)), 1) else m.group()

    text = _JSON_RE.sub(block, text)
    return _QUOTE_RE.sub(quote, _LINES_RE.sub(lines, text))


def _loads(raw: str) -> str:
    try:
        return str(json.loads(raw, strict=False))
    except ValueError:
        return raw


def _strings(block: str) -> list[str]:
    """Every string in a metadata block, and the block itself."""
    found = [block]
    try:
        todo = [json.loads(block[block.index("```json") + 7 : block.rindex("```")])]
    except ValueError:
        return found
    while todo:
        value = todo.pop()
        if isinstance(value, str):
            found.append(value)
        elif isinstance(value, dict):
            todo.extend(value.values())
        elif isinstance(value, list):
            todo.extend(value)
    return found


def _summary_span(text: str) -> tuple[int, int] | None:
    if not text.lstrip().startswith(_SUMMARY_OPEN):
        return None
    start = text.index(_SUMMARY_OPEN) + len(_SUMMARY_OPEN)
    end = text.rfind(_SUMMARY_CLOSE)
    return (start, end) if end >= start else None


def _split_entry(entry: str) -> tuple[str, str]:
    label, sep, body = entry.partition("]: ")
    return (label + sep, body) if sep else ("", entry)
