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
from collections.abc import Callable
from dataclasses import dataclass

# "<label> (untrusted metadata):", or since 2026.11 "<label>: ⟦openclaw:ctx⟧",
# with a timestamp envelope or anything else in front on the same line.
_TAG = r":[ \t]*⟦openclaw:[a-z_-]+⟧"
_LABEL = rf"^[^\n]*(?:\(untrusted[^()\n]*\)\s*:|{_TAG})"
# A block ends at a fence on its own line: JSON has no raw newline inside a
# string, so quoted text cannot fake one. The possessive quantifiers keep a
# long run of blanks or lines from being tried every way, and no block is
# searched past the first fence, or many unclosed ones would take minutes.
_JSON = (
    rf"{_LABEL}\s*```json\s*(?:\{{|\[)(?:[^\n]*+\n(?![ \t]*```))*+"
    r"[^\n]*[\]}][ \t\r]*\n[ \t]*```\s*+"
)
# One message per line, up to a blank line.
_LINES = (
    rf"^[^\n]*{_TAG}[ \t\r]*\n(?!\s*```)"
    r"(?:[^\S\n]*[^\s][^\n]*(?:\n|\Z))++\s*+"
)
_QUOTE = r'^\[Replying to: ("(?:[^"\\\n]|\\.)*+")\]'
_CURRENT = rf"^Current message:[ \t\r]*\n{_QUOTE}[ \t]*(?:\n#[^\s:]+:)?\s*+"

# In a stored summary: the user's own message again, as a JSON string.
_REPEATED = (
    r"^((?:## )?(?:Latest (?:unresolved )?user request(?: context)?"
    r"|Original request of the current turn):?[ \t]*\n?[ \t]*)"
    r'("(?:[^"\\\n]|\\.)*+")'
)

_FLAGS = re.DOTALL | re.IGNORECASE | re.MULTILINE
_JSON_RE = re.compile(_JSON, _FLAGS)
_LINES_RE = re.compile(_LINES, _FLAGS)
_QUOTE_RE = re.compile(_QUOTE, _FLAGS)
_REPEATED_RE = re.compile(_REPEATED, _FLAGS)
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
_RUNTIME_LINE = "runtime: agent="
# OpenClaw 2026.8+ appends a separate user message carrying runtime context
# (temporal context, interrupted inputs) after the real one.
_RUNTIME_CONTEXT = "openclaw runtime context:"
# What stands before each message of a turn that joins several: those that came
# in while OpenClaw was busy, or one that got no answer before the next.
_UNANSWERED = (
    r"\[(?:Earlier unanswered user message\."
    r"|Queued user message from a previous active turn;)[^\]\n]*\]\n"
)
_QUEUED_RE = re.compile(
    rf"^(?:(?:---[ \t]*\n)?Queued #\d+[^\n]*\n|{_UNANSWERED})", re.I | re.M
)
_UNANSWERED_RE = re.compile(_UNANSWERED, re.I)
# Nothing marks where the next message begins after an unanswered one, so
# each blank line before new context or a command may be the place.
_NEXT_RE = re.compile(
    rf"(?<=\n)[ \t]*\n(?=/|\[cron:|\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d|{_LABEL})",
    re.I | re.M,
)

# A line of a message window: "#41 2026-12-30 02:50:01 UTC [reply target] bot: …"
_LINE_HEAD_RE = re.compile(r"^[^\n]*?: ")

# How OpenClaw opens a summary it replays, of a session and of a branch.
_STORED_OPENINGS = (
    "The conversation history before this point was compacted into",
    "The following is a summary of a branch that this conversation",
)
_SUMMARY_OPEN, _SUMMARY_CLOSE = "<conversation>\n", "\n</conversation>"
_ENTRY_RE = re.compile(
    r"(?:\A|\n\n)(?=\[(?:User|Assistant|Tool result)[^\]\n]*\]: )", re.IGNORECASE
)

HIDDEN = "[Replying to: a private reply, not shown]"
HIDDEN_MESSAGE = "(a private message, not shown)"
# Shorter text than this proves nothing when found inside a private reply.
_MIN_MATCH = 8
# The same for text that is no quote: the user may well type a name or a few
# common words that a private reply also holds.
_MIN_PASTE = 16

Private = Callable[[str], bool]


@dataclass(frozen=True)
class Known:
    """What one request says about private text; build it with ``known``.

    ``marker`` finds a private reply's marker in a text, ``pasted`` a reply
    that the user sent on as their own message, ``command`` a message that is
    a private command and ``command_line`` a line that starts with one.
    """

    marker: Private
    pasted: Private
    command: Private
    command_line: Private
    replies: str  # folded private replies and alerts
    reply_lines: frozenset[str]
    secrets: str  # folded private replies and commands of this request
    shown: str  # folded assistant turns the model sees anyway

    def hides(self, body: str, shortest: int = _MIN_MATCH) -> bool:
        """A text repeated from somewhere, with nothing to say who wrote it.

        A part of a message has no marker: the message itself, in the same
        request, gives it away. Assistant advice that ends in "/shop milk"
        reads like the user's command, but stands in ``shown``. A part quoted
        after its message has left the request cannot be recognized."""
        if self.marker(body):
            return True
        part = fold(body)
        if len(part) >= _MIN_MATCH and part in self.shown:
            return False
        return (
            any(map(self.command, {body, strip(body)}))
            or (len(part) >= shortest and part in self.secrets)
            or (len(part) >= _MIN_MATCH and part in self.replies)
        )

    def repeats(self, body: str) -> bool:
        """The user's own message, when it is (or holds a whole line of) a
        private reply or alert."""
        if self.pasted(body):
            return True
        part = fold(body)
        return (len(part) >= _MIN_PASTE and part in self.replies) or any(
            fold(line) in self.reply_lines for line in body.splitlines()
        )


def known(
    *,
    marker: Private,
    pasted: Private,
    command: Private,
    command_line: Private,
    replies: list[str],
    alerts: list[str],
    commands: list[str],
    shown: list[str],
) -> Known:
    """Fold every text once per request, not once per turn. Folded text has no
    line break, so nothing matches across two texts.

    ``alerts`` are messages from outside the conversation, a month of them:
    a quote of a few letters ("yes") would nearly always be found in there."""
    private = [*replies, *alerts]
    lines = (fold(line) for text in private for line in text.splitlines())
    return Known(
        marker=marker,
        pasted=pasted,
        command=command,
        command_line=command_line,
        replies="\n".join(map(fold, private)),
        reply_lines=frozenset(line for line in lines if len(line) >= _MIN_PASTE),
        secrets="\n".join(map(fold, [*replies, *commands])),
        shown="\n".join(map(fold, shown)),
    )


def strip(text: str) -> str:
    """What the user typed: ``text`` without anything OpenClaw put around it.

    The only place that decides this, so a command is known as one wherever
    it stands: as the current message, in the history or in a summary."""
    text = _LEADING_RE.sub("", text, count=1).strip()
    before, newline, last = text.rpartition("\n")
    if newline and last.lstrip().lower().startswith(_RUNTIME_LINE):
        text = before.rstrip()
    text = _TIMESTAMP_ENVELOPE_RE.sub("", text)
    return _AUTOMATION_TAG_RE.sub("", text).strip()


def own_text(text: str) -> str:
    """``strip``, and without the context between messages joined into one."""
    for context in (_JSON_RE, _LINES_RE, _QUOTE_RE):
        text = context.sub("", text)
    return strip(text)


def fold(text: str) -> str:
    """Letters and digits only: Telegram quotes a reply without its Markdown
    and with its line breaks gone."""
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def is_runtime_context(text: str) -> bool:
    """OpenClaw's own message about its state, sent in the user's name."""
    return text.lstrip().lower().startswith(_RUNTIME_CONTEXT)


def _joined(text: str) -> tuple[str, list[tuple[str, str]]]:
    """A turn that joins several messages: what stands before the first, then
    each heading with its message. Put together again they are ``text``."""
    heads = _QUEUED_RE.findall(text)
    start, *parts = _QUEUED_RE.split(text)
    found: list[tuple[str, str]] = []
    for head, part in zip(heads, parts, strict=True):
        begin = 0
        for gap in _NEXT_RE.finditer(part) if _UNANSWERED_RE.match(head) else ():
            found.append((head, part[begin : gap.start()]))
            head, begin = gap.group(), gap.end()
        found.append((head, part[begin:]))
    return start, found


def queued(text: str) -> list[str]:
    """The user's messages in a turn that joins several; [] for a single one."""
    return [strip(part) for _, part in _joined(text)[1]]


def is_summary(text: str) -> bool:
    """A session to be summarized, or the summary of one: no command in it
    was just sent."""
    return _summary_span(text) is not None or text.startswith(_STORED_OPENINGS)


def summary_entries(text: str) -> list[tuple[str, str]]:
    """The (label, text) turns of a session OpenClaw asks to be summarized."""
    if (span := _summary_span(text)) is None:
        return []
    entries = _ENTRY_RE.split(text[slice(*span)])
    return [_split_entry(entry) for entry in entries if entry]


def is_user_entry(label: str) -> bool:
    """A turn of a summary request that the user wrote, or nobody we know."""
    return not label or label[1:].lower().startswith("user")


def without_private(text: str, known: Known) -> str:
    """``text`` without the private messages its context repeats."""
    if is_runtime_context(text):
        return _prose(text, known)
    if (span := _summary_span(text)) is None:
        kept = _scrub(text, known)
        return _prose(kept, known) if is_summary(text) else _queue(kept, known)
    cleaned = [
        (label, _entry(label, body, known)) for label, body in summary_entries(text)
    ]
    start, end = span
    return (
        text[:start]
        + "\n\n".join(f"{label}{body}" for label, body in cleaned if body is not None)
        + _prose(_scrub(text[end:], known), known)
    )


def _entry(label: str, text: str, known: Known) -> str | None:
    """One message that is repeated whole, scrubbed; None when it is private.

    Also None when a marker still shows afterwards: OpenClaw cuts the middle
    out of a long one, so its context may no longer be readable. Only what
    the user wrote can be a command: the assistant may explain one."""
    kept = _queue(_scrub(text, known), known)
    if known.marker(kept):
        return None
    if is_user_entry(label) and (
        known.command(strip(text))
        or known.command(kept)
        or known.repeats(own_text(text))
    ):
        return None
    return kept


def _queue(text: str, known: Known) -> str:
    """Without the private commands among messages joined into one turn."""
    start, found = _joined(text)
    return start + "".join(
        head + (f"{HIDDEN_MESSAGE}\n\n" if known.command(strip(part)) else part)
        for head, part in found
    )


def _prose(text: str, known: Known) -> str:
    """Free text that may repeat a message anywhere, without private lines.

    A reply whose marker stands alone runs to the next heading or tag."""
    kept: list[str] = []
    in_reply = False
    for line in text.splitlines(keepends=True):
        part = fold(line)
        long = len(part) >= _MIN_PASTE
        marked = known.marker(line)
        in_reply = (in_reply and not line.startswith(("#", "<"))) or (
            marked and not long
        )
        if in_reply or marked:
            continue
        if not (long and part in known.shown) and (
            known.command_line(line)
            or (long and (part in known.secrets or part in known.replies))
        ):
            continue
        kept.append(line)
    return "".join(kept)


def _scrub(text: str, known: Known) -> str:
    """Wherever it stands: OpenClaw also joins queued messages into one."""

    def block(m: re.Match) -> str:
        return "" if any(map(known.hides, _strings(m.group()))) else m.group()

    def lines(m: re.Match) -> str:
        label, *rest = re.findall(r"[^\n]*\n|[^\n]+", m.group())
        kept = [
            line
            for line in rest
            if not any(map(known.hides, {line, _LINE_HEAD_RE.sub("", line, count=1)}))
        ]
        return label + "".join(kept) if any(map(str.strip, kept)) else ""

    def quote(m: re.Match) -> str:
        return HIDDEN if known.hides(_loads(m.group(1)), 1) else m.group()

    def repeated(m: re.Match) -> str:
        kept = _entry("", _loads(m.group(2)), known)
        return m.group(1) + json.dumps(kept or HIDDEN_MESSAGE, ensure_ascii=False)

    text = _REPEATED_RE.sub(repeated, text)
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
