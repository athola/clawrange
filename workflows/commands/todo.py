"""/todo, /todos and /shop: the Home Assistant to-do lists.

Adds and listings are answered by deterministic code from HA. Item text is
attacker-reachable, so replies carry the homelab marker and never reach an
LLM.
"""

from __future__ import annotations

from dataclasses import dataclass

from homelab import HOMELAB_NOT_CONFIGURED, HOMELAB_REPLY_MARKER
from homelab import service as homelab_service
from homelab.config import HomelabConfig

from .registry import Command, Ctx, HelpLine, Parsed

TODO_OWN_MESSAGE = (
    "Send `/todo`/`/shop` with its item as its own message; nothing was added."
)


LLM_HINT = (
    "You cannot add, change or read to-do or shopping list items, and you "
    "must never write /todo or /shop text yourself. If asked to add items, "
    "tell the user to send /todo (or /shop) followed by the items, one per "
    "line, as their own message."
)


@dataclass(frozen=True)
class TodoReq(Parsed):
    word: str = ""  # "todo" or "shop" for an add; "" (both) or "shop" to list
    item: str = ""


def _parse(word: str, args: str) -> TodoReq | None:
    if word == "todos":  # the alias only lists
        return None if args else TodoReq(writes=False)
    if args:
        return TodoReq(writes=True, word=word, item=args)
    return TodoReq(writes=False, word="shop" if word == "shop" else "")


async def _run(req: TodoReq, ctx: Ctx) -> str:
    cfg = HomelabConfig.from_profile(ctx.profile) if ctx.profile is not None else None
    if cfg is None or not cfg.configured:
        return HOMELAB_NOT_CONFIGURED
    if req.writes:
        return await homelab_service.add_todo(cfg, req.word, req.item)
    return await homelab_service.list_todos(cfg, req.word)


def _list_command(
    name: str, aliases: tuple[str, ...], usage: tuple[HelpLine, ...], menu: str
) -> Command:
    return Command(
        name=name,
        aliases=aliases,
        group="LISTS (Home Assistant to-do)",
        usage=usage,
        menu=menu,
        marker=HOMELAB_REPLY_MARKER,
        own_message=TODO_OWN_MESSAGE,
        parse=_parse,
        run=_run,
        multiline=True,  # "/todo" then one item per line
        llm_hint=LLM_HINT,
    )


TODO = _list_command(
    "todo",
    ("todos",),
    (
        HelpLine("/todo <text>", "Add to the Todo list; a;b adds two items"),
        HelpLine("/todo", "Show open items on both lists"),
        HelpLine("/todo + lines", "/todo, then one item per line (paste a list)"),
    ),
    "Add: /todo <item>. Alone: show both lists",
)
SHOP = _list_command(
    "shop",
    (),
    (
        HelpLine("/shop <text>", "Add to the Shopping list; a, b adds two items"),
        HelpLine("/shop", "Show the Shopping list"),
    ),
    "Add: /shop <item>. Alone: show shopping list",
)
