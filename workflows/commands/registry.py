"""One matcher and one dispatch for every registered chat command.

A command is data: its words, help lines, menu entry, reply marker, the
refusal for a write sent inside a longer message, and two functions. The
registry applies the TR-018 rule once for all of them: a write runs only
when it is the whole message; a read may also be the last line.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("clawrange.commands")  # app.py's handler

# "/" or "!", an ASCII word, then optional single-line arguments.
# The arguments start at a non-space, so a long run of spaces has one split.
_COMMAND_RE = re.compile(
    r"[!/]([a-z][a-z0-9_]*)(?:[ \t]+([^\s][^\r\n]*))?", re.I | re.A
)

# What may sit in front of a command in pasted text: bullets, quote marks,
# "1.", a "[ ]" box, spaces and invisible characters.
_LEAD_RE = re.compile(r"(?:\[[ xX]\]|\d{1,3}[.)]|[^\w/!])*")
# Anything that cannot continue a word or a path ends it: a no-break space or
# a colon must not hide a command, while "/etc/hosts" is not one.
_LEADING_WORD_RE = re.compile(r"[!/]([a-z][a-z0-9_]*)(?![a-z0-9_/.-])", re.I | re.A)

COMMAND_IN_LIST = (
    "/{word} is a command, not a list item; nothing was added. Send it as "
    "its own message."
)


def leading_command(line: str) -> str | None:
    """The command word that leads ``line`` once list markers are removed."""
    line = "".join(ch for ch in line if unicodedata.category(ch) != "Cf")
    m = _LEADING_WORD_RE.match(_LEAD_RE.sub("", line, count=1))
    return m.group(1).lower() if m else None


@dataclass(frozen=True)
class HelpLine:
    usage: str
    summary: str


@dataclass(frozen=True)
class Parsed:
    """A command's typed request. ``writes`` drives the whole-message rule."""

    writes: bool


@dataclass(frozen=True)
class Ctx:
    """What a handler may use. Injected, so handlers never read globals."""

    brain_db: Any
    profile: Any
    scheduler: Any


@dataclass(frozen=True)
class Command:
    name: str
    aliases: tuple[str, ...]
    group: str
    usage: tuple[HelpLine, ...]
    menu: str | None  # Telegram menu description; None keeps it off the menu
    marker: str  # leads every reply, so the proxy keeps it out of LLM history
    own_message: str  # reply when a write arrives on the last line
    parse: Callable[[str, str], Parsed | None]  # (word, args) -> request
    run: Callable[[Any, Ctx], Awaitable[str]]
    # True: when the command is the first line, the lines below it join its
    # arguments (a pasted list). The command must still lead the message, and
    # a known command among the items refuses the whole message.
    multiline: bool = False
    # One sentence for the model's trailing reminder: how a chat message
    # that wants this command should be answered. The model cannot run it.
    llm_hint: str = ""


@dataclass(frozen=True)
class Match:
    command: Command
    request: Parsed | None  # None when refused
    refusal: str | None = None


class Registry:
    def __init__(self, commands: Iterable[Command], legacy: Iterable[str] = ()):
        """``legacy`` names the commands answered outside the registry."""
        self.commands = tuple(commands)
        self._by_word: dict[str, Command] = {}
        for cmd in self.commands:
            for word in (cmd.name, *cmd.aliases):
                if word in self._by_word:
                    raise ValueError(f"chat command word registered twice: {word}")
                self._by_word[word] = cmd
        self._known = frozenset(legacy) | frozenset(self._by_word)

    def _command_among(self, args: str) -> str | None:
        """A known command word that leads one of the pasted items, or None."""
        # str.splitlines(), as split_items uses: "\u2028" or "\x85" starts
        # a new item there, so it must start one here too.
        for line in args.splitlines():
            for item in re.split(r"[;,]", line):
                word = leading_command(item)
                if word in self._known:
                    return word
        return None

    def takes_lines_below(self, text: str) -> bool:
        """True when the first line is a command that owns the lines under it,
        so no line below may be read as a command of its own."""
        first, _, below = text.strip().partition("\n")
        m = _COMMAND_RE.fullmatch(first.strip())
        cmd = self._by_word.get(m.group(1).lower()) if m else None
        return bool(cmd and cmd.multiline and below.strip())

    def _parse_line(self, line: str, below: str = "") -> Match | None:
        m = _COMMAND_RE.fullmatch(line)
        if not m:
            return None
        word = m.group(1).lower()
        cmd = self._by_word.get(word)
        if cmd is None or (below and not cmd.multiline):
            return None
        args = "\n".join(p for p in ((m.group(2) or "").strip(), below) if p)
        request = cmd.parse(word, args)
        if request is None:
            return None
        if cmd.multiline and (found := self._command_among(args)):
            return Match(cmd, None, refusal=COMMAND_IN_LIST.format(word=found))
        return Match(cmd, request)

    def match(self, text: str) -> Match | None:
        """The command in ``text`` (already stripped of OpenClaw envelopes)."""
        text = text.strip()
        if hit := self._parse_line(text):
            return hit
        first, _, below = text.partition("\n")
        if below.strip() and (hit := self._parse_line(first.strip(), below.strip())):
            return hit
        last_line = text.rsplit("\n", 1)[-1].strip()
        if last_line == text or not (hit := self._parse_line(last_line)):
            return None
        if hit.request is None or hit.request.writes:
            return Match(hit.command, None, refusal=hit.command.own_message)
        return hit

    async def dispatch(self, text: str, ctx: Ctx) -> str | None:
        """The full reply, marker first, or None when no command matched."""
        m = self.match(text)
        if m is None:
            return None
        cmd = m.command
        if m.request is None:
            body = m.refusal or ""
        else:
            try:
                body = await cmd.run(m.request, ctx)
            except Exception as exc:
                logger.exception("/%s failed", cmd.name)
                kind = type(exc).__name__
                body = f"/{cmd.name} failed ({kind}); see the workflows logs."
        return f"{cmd.marker}\n{body}"

    def llm_hints(self) -> str:
        """The commands' hints for the model, one line each ("" if none)."""
        return "\n".join(dict.fromkeys(c.llm_hint for c in self.commands if c.llm_hint))

    def words(self) -> frozenset[str]:
        return frozenset(self._by_word)

    def markers(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(cmd.marker for cmd in self.commands))

    def menu(self) -> list[dict[str, str]]:
        return [
            {"command": cmd.name, "description": cmd.menu}
            for cmd in self.commands
            if cmd.menu is not None
        ]

    def help_text(self) -> str:
        groups: dict[str, list[HelpLine]] = {}
        for cmd in self.commands:
            groups.setdefault(cmd.group, []).extend(cmd.usage)
        width = max(
            (len(h.usage) for lines in groups.values() for h in lines), default=0
        )
        sections = []
        for group, lines in groups.items():
            rows = [f"  {h.usage:<{width}}  {h.summary}" for h in lines]
            sections.append("\n".join([group, *rows]))
        return "\n\n".join(sections)
