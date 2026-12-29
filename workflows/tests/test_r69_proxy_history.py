"""The filter that keeps private and poisoned turns from every model."""

import json
import time

import pytest

import llm_proxy
from commands import REGISTRY
from homelab import HOMELAB_REPLY_MARKER
from ledger import LEDGER_REPLY_MARKER

CTX = 'Conversation info: ⟦openclaw:ctx⟧\n```json\n{"chat": 1}\n```\n\n'


def _turn(role: str, content, **extra) -> dict:
    return {"role": role, "content": content, **extra}


def _parts(text: str) -> list[dict]:
    return [{"type": "text", "text": text}]


@pytest.mark.parametrize("shape", [str, _parts], ids=["text", "parts"])
@pytest.mark.parametrize(
    "marker", [HOMELAB_REPLY_MARKER, LEDGER_REPLY_MARKER, *REGISTRY.markers()]
)
def test_a_marked_reply_is_dropped_in_either_shape(marker, shape):
    turn = _turn("assistant", shape(f"{marker}\nprivate"))
    assert llm_proxy._forwardable_history([turn]) == []


@pytest.mark.parametrize(
    "text",
    [
        "/ledger add 100 income acme",
        CTX + "/ledger month",
        "note this\n- /ledger add 5 expense acme",
        "/todo buy milk",
        CTX + "/shop eggs",
    ],
)
def test_a_command_code_answered_is_dropped(text):
    assert llm_proxy._forwardable_history([_turn("user", text)]) == []
    assert llm_proxy._forwardable_history([_turn("user", _parts(text))]) == []


def test_ordinary_turns_are_kept_in_order():
    history = [
        _turn("system", "You are helpful."),
        _turn("user", "what is a ledger?"),
        _turn("assistant", "A book of accounts."),
        _turn("user", f"what does {HOMELAB_REPLY_MARKER} mean?"),
        _turn("tool", "result", tool_call_id="1"),
    ]
    assert llm_proxy._forwardable_history(history) == history


def test_a_deferral_is_dropped_but_a_tool_call_never_is():
    text = "Hold on, first let me read my context, then I'll prepare."
    deferral = _turn("assistant", text)
    call = _turn("assistant", text, tool_calls=[{"id": "1"}])
    assert llm_proxy._forwardable_history([deferral, call]) == [call]


LABELS = {
    "2026.11 context": "Conversation info: ⟦openclaw:ctx⟧\n",
    "metadata": "Conversation info (untrusted metadata):\n",
    "context": "Replied message (untrusted, for context):\n",
    "timestamp": "[Sun 2026-11-29 15:04 CST] Conversation info: ⟦openclaw:ctx⟧\n",
}


@pytest.mark.parametrize("shape", [str, _parts], ids=["text", "parts"])
@pytest.mark.parametrize("label", LABELS.values(), ids=LABELS.keys())
@pytest.mark.parametrize(
    "marker", [HOMELAB_REPLY_MARKER, LEDGER_REPLY_MARKER, *REGISTRY.markers()]
)
def test_a_private_reply_quoted_in_metadata_is_dropped(marker, label, shape):
    """Wherever it sits in the block, in a past turn and in the current one."""
    quote = {"id": 7, "reply": {"to": [{"body": f"> {marker}\n#4 $1,250 acme```}}"}]}}
    block = f"{label}```json\n{json.dumps(quote, indent=2)}\n```\n\n"
    turns = [
        _turn("user", shape(CTX + block + "what is this?")),
        _turn("assistant", "Something private."),
        _turn("user", shape(block + "and now?")),
    ]
    assert llm_proxy._forwardable_history(turns) == [
        _turn("user", shape(CTX + "what is this?")),
        turns[1],
        _turn("user", shape("and now?")),
    ]


@pytest.mark.parametrize("start", ["", CTX], ids=["alone", "after a block"])
def test_a_long_run_of_blanks_is_read_quickly(start):
    began = time.perf_counter()
    llm_proxy._forwardable_history([_turn("user", start + " " * 50_000)])
    assert time.perf_counter() - began < 2
