"""One matcher and one dispatch for every registered chat command.

A command is data: its words, help lines, menu entry, reply marker, the
refusal for a write sent inside a longer message, and two functions. The
registry applies the TR-018 rule once for all of them: a write runs only
when it is the whole message; a read may also be the last line.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("clawrange.commands")  # app.py's handler

# "/" or "!", an ASCII word, then optional single-line arguments.
_COMMAND_RE = re.compile(r"[!/]([a-z][a-z0-9_]*)(?:[ \t]+([^\r\n]+))?", re.I | re.A)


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
    # arguments (a pasted list). The command must still lead the message.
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
    def __init__(self, commands: Iterable[Command]):
        self.commands = tuple(commands)
        self._by_word: dict[str, Command] = {}
        for cmd in self.commands:
            for word in (cmd.name, *cmd.aliases):
                if word in self._by_word:
                    raise ValueError(f"chat command word registered twice: {word}")
                self._by_word[word] = cmd

    def _parse_line(self, line: str, below: str = "") -> tuple[Command, Parsed] | None:
        m = _COMMAND_RE.fullmatch(line)
        if not m:
            return None
        word = m.group(1).lower()
        cmd = self._by_word.get(word)
        if cmd is None or (below and not cmd.multiline):
            return None
        args = "\n".join(p for p in ((m.group(2) or "").strip(), below) if p)
        request = cmd.parse(word, args)
        return None if request is None else (cmd, request)

    def match(self, text: str) -> Match | None:
        """The command in ``text`` (already stripped of OpenClaw envelopes)."""
        text = text.strip()
        if hit := self._parse_line(text):
            return Match(*hit)
        first, _, below = text.partition("\n")
        if below.strip() and (hit := self._parse_line(first.strip(), below.strip())):
            return Match(*hit)
        last_line = text.rsplit("\n", 1)[-1].strip()
        if last_line == text or not (hit := self._parse_line(last_line)):
            return None
        cmd, request = hit
        if request.writes:
            return Match(cmd, None, refusal=cmd.own_message)
        return Match(cmd, request)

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
