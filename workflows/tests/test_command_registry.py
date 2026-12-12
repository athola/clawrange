"""The chat command registry: one matcher and one dispatch for every command."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

import chat_commands
import llm_proxy
from commands import REGISTRY
from commands.registry import Command, Ctx, HelpLine, Parsed, Registry

OWN = "Send `/note <text>` as its own message; nothing was saved."


@dataclass(frozen=True)
class NoteReq(Parsed):
    text: str = ""


def _parse(word: str, args: str) -> NoteReq | None:
    if word == "notes":
        return None if args else NoteReq(writes=False)
    return NoteReq(writes=bool(args), text=args)


async def _run(req: Parsed, ctx: Ctx) -> str:
    assert isinstance(req, NoteReq)
    if req.text == "boom":
        raise RuntimeError("secret detail")
    ctx.profile.append(req.text)
    return f"saved {req.text}" if req.writes else "all notes"


NOTE = Command(
    name="note",
    aliases=("notes",),
    group="NOTES",
    usage=(HelpLine("/note <text>", "Save a note"),),
    menu="Save a note",
    marker="[notes]",
    own_message=OWN,
    parse=_parse,
    run=_run,
)
HIDDEN = Command(
    name="hush",
    aliases=(),
    group="NOTES",
    usage=(HelpLine("/hush", "Quiet"),),
    menu=None,
    marker="[notes]",
    own_message="",
    parse=lambda word, args: Parsed(writes=False),
    run=lambda req, ctx: _const("hushed"),
)


async def _const(text: str) -> str:
    return text


@pytest.fixture()
def reg() -> Registry:
    return Registry((NOTE, HIDDEN))


def ctx() -> Ctx:
    return Ctx(brain_db=None, profile=[], scheduler=None)


@pytest.mark.parametrize(
    "msg, text, writes",
    [
        ("/note buy milk", "buy milk", True),
        ("!note buy milk", "buy milk", True),
        ("  /NOTE   two  words ", "two  words", True),
        ("/note", "", False),
        ("/notes", "", False),
        ("context\n/note", "", False),
    ],
)
def test_match_runs_whole_message_and_last_line_reads(reg, msg, text, writes):
    m = reg.match(msg)
    assert m is not None and m.command is NOTE and m.refusal is None
    assert m.request == NoteReq(writes=writes, text=text)


def test_write_on_the_last_line_is_refused(reg):
    m = reg.match("fwd\n/note buy milk")
    assert m is not None and m.refusal == OWN and m.request is None


@pytest.mark.parametrize(
    "msg",
    [
        "please /note x",  # not at the start
        "/note x\nmore",  # multi-line write: not a command at all
        "/notebook",  # a longer word
        "/note-x",
        "/notes x",  # the alias's parse declines it
        "/unknown",
        "",
        "/ note x",
        "/note x".replace("t", "т"),  # Cyrillic te: not ASCII
    ],
)
def test_non_commands_do_not_match(reg, msg):
    assert reg.match(msg) is None


@pytest.mark.asyncio
async def test_dispatch_prefixes_the_marker_and_runs(reg):
    c = ctx()
    assert await reg.dispatch("/note milk", c) == "[notes]\nsaved milk"
    assert c.profile == ["milk"]


@pytest.mark.asyncio
async def test_dispatch_refusal_runs_nothing(reg):
    c = ctx()
    assert await reg.dispatch("fwd\n/note milk", c) == f"[notes]\n{OWN}"
    assert c.profile == []


@pytest.mark.asyncio
async def test_dispatch_non_command_is_none(reg):
    assert await reg.dispatch("hello", ctx()) is None


@pytest.mark.asyncio
async def test_dispatch_hides_exception_detail(reg, caplog):
    reply = await reg.dispatch("/note boom", ctx())
    assert reply == "[notes]\n/note failed (RuntimeError); see the workflows logs."
    assert "secret detail" not in reply
    assert "secret detail" in caplog.text


def test_duplicate_words_are_rejected():
    with pytest.raises(ValueError, match="note"):
        Registry((NOTE, NOTE))


def test_words_markers_menu_and_help(reg):
    assert reg.words() == frozenset({"note", "notes", "hush"})
    assert reg.markers() == ("[notes]",)
    assert reg.menu() == [{"command": "note", "description": "Save a note"}]
    help_text = reg.help_text()
    assert help_text.startswith("NOTES\n")
    assert "/note <text>" in help_text and "Save a note" in help_text
    assert "/hush" in help_text


# ─── the real registry, wired into the proxy ────────────────────────

OPENCLAW_JSON = Path(__file__).parents[2] / "openclaw" / "config" / "openclaw.json"


def _find_key(node, key):
    if isinstance(node, dict):
        if key in node:
            return node[key]
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            if (found := _find_key(child, key)) is not None:
                return found
    return None


def test_telegram_menu_matches_the_registry():
    menu = _find_key(json.loads(OPENCLAW_JSON.read_text()), "customCommands")
    assert menu == REGISTRY.menu()


@pytest.mark.parametrize("word", sorted(REGISTRY.words()))
def test_registry_words_are_disjoint_from_legacy_commands(word):
    for msg in (f"/{word}", f"/{word} x"):
        assert chat_commands._extract_task_command(msg) is None
        assert chat_commands._extract_marketing_command(msg) is None
        assert chat_commands._extract_persona_command(msg) is None
        assert chat_commands._extract_home_command(msg) is None
        assert msg not in llm_proxy._HELP_COMMANDS | llm_proxy._TIER_COMMANDS


def test_every_registry_marker_is_stripped_from_history():
    for marker in REGISTRY.markers():
        assert marker in llm_proxy._POISON_MARKERS
    assert len(llm_proxy._POISON_MARKERS) == len(set(llm_proxy._POISON_MARKERS))


def test_help_covers_every_registered_usage():
    text = chat_commands._handle_help().body.decode()
    for cmd in REGISTRY.commands:
        for line in cmd.usage:
            assert line.usage in text


def test_failures_log_under_the_clawrange_logger(reg, caplog):
    # app.py attaches the docker-logs handler to "clawrange" only.
    from commands import registry

    assert registry.logger.name.startswith("clawrange.")


# ─── multiline commands: the command on the first line, a list below ───


def _list_parse(word: str, args: str) -> NoteReq | None:
    return NoteReq(writes=bool(args), text=args)


LISTCMD = Command(
    name="list",
    aliases=(),
    group="NOTES",
    usage=(HelpLine("/list", "A list"),),
    menu=None,
    marker="[notes]",
    own_message=OWN,
    parse=_list_parse,
    run=_run,
    multiline=True,
)


@pytest.mark.parametrize(
    "msg, text",
    [
        ("/list\na\nb", "a\nb"),
        ("/list first\nsecond", "first\nsecond"),
        ("  /LIST \n a \n", "a"),
    ],
)
def test_multiline_command_takes_the_lines_below_it(msg, text):
    m = Registry((LISTCMD,)).match(msg)
    assert m is not None and m.refusal is None
    assert m.request == NoteReq(writes=True, text=text)


def test_multiline_still_refuses_a_write_on_the_last_line():
    m = Registry((LISTCMD,)).match("pasted text\n/list a")
    assert m is not None and m.refusal == OWN


def test_multiline_command_must_be_on_the_first_line():
    assert Registry((LISTCMD,)).match("hello\n/list\na") is None


def test_single_line_command_ignores_lines_below(reg):
    assert reg.match("/note x\nmore") is None


@pytest.mark.parametrize("pad", [" " * 60_000, "\t" * 60_000])
def test_long_whitespace_runs_match_in_linear_time(pad):
    import time

    reg = Registry((LISTCMD,))
    started = time.perf_counter()
    reg.match(f"/list{pad}x\r\ry")
    chat_commands._extract_ledger_command(f"/ledger{pad}x\r\ry")
    assert time.perf_counter() - started < 1.0


def test_legacy_words_cover_every_command_the_proxy_answers():
    """A new legacy command must be listed, or a paste could hide it."""
    from commands import LEGACY_WORDS

    answered = {
        c.lstrip("!/")
        for c in (
            *llm_proxy._HELP_COMMANDS,
            *llm_proxy._TIER_COMMANDS,
            *chat_commands._MARKETING_PREFIXES,
            *chat_commands._PERSONA_COMMANDS,
        )
        if c[0] in "!/"
    }
    assert answered | {"task", "tasks", "home", "net", "ledger"} <= LEGACY_WORDS
    assert not LEGACY_WORDS & REGISTRY.words()
