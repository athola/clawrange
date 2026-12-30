"""/todo and /shop: add to and list Home Assistant to-do lists. Synthetic data only."""

import json

import httpx
import pytest

from errors import UpstreamError
from homelab import sources, todo
from homelab.config import HomelabConfig

TOKEN = "ha-secret-token"
CFG = HomelabConfig.from_block(
    {"home_assistant": {"url": "http://192.0.2.5:8123", "token": TOKEN}}
)


# ─── Pure: list config and item text ────────────────────────────────


def test_parse_todo_lists_accepts_known_words():
    assert todo.parse_todo_lists(
        {"todo": "todo.todo", "shop": "todo.shopping_list"}
    ) == (("shop", "todo.shopping_list"), ("todo", "todo.todo"))


def test_parse_todo_lists_none_is_empty():
    assert todo.parse_todo_lists(None) == ()


@pytest.mark.parametrize(
    "raw, match",
    [
        (["todo.todo"], "mapping"),
        ({"chores": "todo.todo"}, "unknown list words"),
        ({"todo": "light.lamp"}, "todo entity"),
        ({"todo": "todo.*"}, "todo entity"),
        ({"todo": 5}, "todo entity"),
    ],
)
def test_parse_todo_lists_rejects_bad_values(raw, match):
    with pytest.raises(ValueError, match=match):
        todo.parse_todo_lists(raw)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("  buy milk  ", "buy milk"),
        ("call   the\tdentist", "call the dentist"),
        ("bad\x00char", "badchar"),
        ("Café ☕", "Café ☕"),
        ("", None),
        ("   ", None),
        ("x" * (todo.ITEM_MAX + 1), None),
        # Zero-width and bidi format chars would make two items look equal
        # in the list but differ in HA, so remove_item could never match.
        ("milk​shake", "milkshake"),
        ("oat‮milk", "oatmilk"),
    ],
)
def test_clean_item(raw, expected):
    assert todo.clean_item(raw) == expected


@pytest.mark.parametrize("raw", ["todo.foo buy milk", "light.kitchen off", "<b>x</b>"])
def test_clean_item_keeps_entity_and_tag_shaped_text_as_literal(raw):
    # Item text is stored data, never parsed as a target or markup here.
    # Entity-shaped tokens only matter once text reaches an LLM (Part B
    # sanitizer); HTML escaping is OpenClaw's markdownToTelegramHtml step.
    assert todo.clean_item(raw) == raw


def test_render_items_does_not_turn_entity_text_into_a_target():
    text = todo.render_items("Shop", ["todo.foo buy milk"])
    assert text == "Shop (1 open)\n• todo.foo buy milk"


def test_render_items_escapes_and_counts():
    text = todo.render_items("Todo", ["buy *milk*", "fix [link](http://e.example)"])
    assert text.startswith("Todo (2 open)")
    assert "\\*milk\\*" in text
    assert "\\[link]" in text


def test_render_items_empty():
    assert todo.render_items("Shopping", []) == "Shopping: nothing open."


# ─── Local file key ─────────────────────────────────────────────────


def test_local_file_sets_todo_lists(tmp_path):
    path = tmp_path / "ha-local.yaml"
    path.write_text(
        "ignore_entities: [sensor.dead]\n"
        "todo_lists: {todo: todo.todo, shop: todo.shopping_list}\n"
    )
    cfg = HomelabConfig.from_block({"home_assistant": {"local_file": str(path)}})
    assert cfg.local_error == ""
    assert dict(cfg.todo_lists) == {"todo": "todo.todo", "shop": "todo.shopping_list"}
    assert cfg.watch.ignore_entities == ("sensor.dead",)


def test_bad_todo_lists_drops_the_file_without_echoing_it(tmp_path):
    path = tmp_path / "ha-local.yaml"
    path.write_text("todo_lists: {todo: light.secret_lamp}\n")
    cfg = HomelabConfig.from_block({"home_assistant": {"local_file": str(path)}})
    assert "todo_lists" in cfg.local_error
    assert "secret_lamp" not in cfg.local_error
    assert cfg.todo_lists == ()


# ─── HA calls ───────────────────────────────────────────────────────


def _transport(routes, seen):
    def handler(request):
        seen.append(request)
        status, body = routes[request.url.path]
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_add_todo_item_posts_item_text():
    seen = []
    t = _transport({"/api/services/todo/add_item": (200, [])}, seen)
    await sources.add_todo_item(CFG, "todo.todo", "buy milk", transport=t)
    assert json.loads(seen[0].content) == {"entity_id": "todo.todo", "item": "buy milk"}
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.asyncio
async def test_fetch_todo_items_reads_open_summaries():
    seen = []
    body = {
        "changed_states": [],
        "service_response": {
            "todo.todo": {
                "items": [
                    {"summary": "a", "uid": "1", "status": "needs_action"},
                    {"summary": "b", "uid": "2", "status": "needs_action"},
                ]
            }
        },
    }
    t = _transport({"/api/services/todo/get_items": (200, body)}, seen)
    assert await sources.fetch_todo_items(CFG, "todo.todo", transport=t) == ["a", "b"]
    assert "return_response" in str(seen[0].url)
    assert json.loads(seen[0].content) == {
        "entity_id": "todo.todo",
        "status": "needs_action",
    }


@pytest.mark.asyncio
async def test_fetch_todo_items_wrong_shape_raises():
    t = _transport({"/api/services/todo/get_items": (200, {"nope": 1})}, [])
    with pytest.raises(UpstreamError, match="shape"):
        await sources.fetch_todo_items(CFG, "todo.todo", transport=t)


@pytest.mark.asyncio
async def test_add_todo_failure_raises_without_token():
    t = _transport({"/api/services/todo/add_item": (500, "boom")}, [])
    with pytest.raises(UpstreamError, match="500") as exc:
        await sources.add_todo_item(CFG, "todo.todo", "x", transport=t)
    assert TOKEN not in str(exc.value)


# ─── multi-item adds ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "word, text, expected",
    [
        ("shop", "milk, eggs, bread", ["milk", "eggs", "bread"]),
        ("shop", "milk; eggs", ["milk", "eggs"]),
        ("shop", "milk,", ["milk"]),  # a trailing separator is not an item
        ("shop", " , ;", []),
        # A comma between two digits belongs to the number.
        ("shop", "1,5 l milk, eggs", ["1,5 l milk", "eggs"]),
        ("shop", "rice 1,000 g;6 eggs,2 limes", ["rice 1,000 g", "6 eggs", "2 limes"]),
        ("shop", "cola 7, 2 limes", ["cola 7", "2 limes"]),
        ("todo", "call mum, ask about Sunday", ["call mum, ask about Sunday"]),
        ("todo", "file taxes; renew passport", ["file taxes", "renew passport"]),
        ("todo", "one item", ["one item"]),
    ],
)
def test_split_items(word, text, expected):
    assert todo.split_items(word, text)[0] == expected


@pytest.mark.parametrize(
    "word, text, expected",
    [
        ("todo", "a\nb", ["a", "b"]),
        (
            "todo",
            "◦ edge beds\n• wash toys\n- seal steps\n* x\n2. y\n3) z",
            ["edge beds", "wash toys", "seal steps", "x", "y", "z"],
        ),
        ("todo", "```\n◦ a\n```", ["a"]),  # a pasted code fence is not an item
        (
            "todo",
            "◦ open one\n✓ done one\n✔ done\n☑ done\n✅ done\n[x] done\n[ ] open two",
            ["open one", "open two"],
        ),  # ticked items are already done
        ("shop", "milk, eggs\n◦ bread", ["milk", "eggs", "bread"]),
        (
            "todo",
            "call mum, ask about Sunday\nbook dentist",
            ["call mum, ask about Sunday", "book dentist"],
        ),
        ("todo", "2026 taxes", ["2026 taxes"]),  # a number alone is not a bullet
    ],
)
def test_split_items_takes_one_item_per_line(word, text, expected):
    assert todo.split_items(word, text)[0] == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        # A marker needs a space after it; a number or sign that starts the
        # text is part of the item.
        ("1.5 l milk", ["1.5 l milk"]),
        ("7.30 dentist", ["7.30 dentist"]),
        ("-18C bags", ["-18C bags"]),
        ("*urgent* call", ["*urgent* call"]),
        ("•milk", ["milk"]),  # phones paste bullets with no space
        ("-\n1.\n•", []),  # a marker alone is not an item
        # Markdown checklists: bullet first, then the box.
        ("- [ ] open\n- [x] done\n* [X] done\n1. [ ] two", ["open", "two"]),
        ("- ✓ done\n- ☐ open", ["open"]),
    ],
)
def test_split_items_keeps_the_item_text(text, expected):
    assert todo.split_items("todo", text)[0] == expected


def test_render_items_caps_the_list_and_says_so():
    items = [f"item {n}" for n in range(todo.SHOWN_MAX + 2)]
    lines = todo.render_items("Todo", items).splitlines()
    assert lines[0] == "Todo (32 open)"
    assert len(lines) == 1 + 30 + 1
    assert lines[-1] == "… and 2 more in Home Assistant"
