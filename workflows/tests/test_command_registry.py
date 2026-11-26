"""The chat command registry: one matcher and one dispatch for every command."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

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
