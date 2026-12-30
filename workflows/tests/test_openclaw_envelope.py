"""What OpenClaw puts in front of a Telegram message, as it really writes it.

``fixtures/openclaw/context-2026.11.6.json`` is the output of OpenClaw 2026.11.6's
own functions (``buildInboundUserContextPrefix`` and the summary serializer)
for invented messages: each value ends where the user's text begins.
"""

import json
import time
from pathlib import Path

import pytest

import llm_proxy
import openclaw_envelope
from ledger import LEDGER_REPLY_MARKER

FORMS = json.loads(
    (Path(__file__).parent / "fixtures/openclaw/context-2026.11.6.json").read_text()
)
SUMMARY = FORMS.pop("summary")
PRIVATE = {
    "role": "assistant",
    "content": f"{LEDGER_REPLY_MARKER}\n\n*December*\nincome acme $450.00\n",
}
ASIDE = {"role": "assistant", "content": "The bins go out on Tuesday."}


def _user(text: str) -> dict:
    return {"role": "user", "content": text}


def _seen(*messages: dict) -> str:
    return json.dumps(llm_proxy._forwardable_history(list(messages)))


@pytest.mark.parametrize("prefix", FORMS.values(), ids=FORMS.keys())
@pytest.mark.parametrize(
    "text", ["/ledger month", "/tier", "/task buy milk", "/home", "two\n\nlines"]
)
def test_the_users_own_text_is_found_behind_every_form(prefix, text):
    assert llm_proxy._get_last_user_message([_user(prefix + text)]) == text


@pytest.mark.parametrize("parts", [False, True], ids=["text", "parts"])
@pytest.mark.parametrize("form", FORMS)
def test_no_form_carries_a_ledger_reply_to_a_model(form, parts):
    text = FORMS[form] + "what is this?"
    turn = _user([{"type": "text", "text": text}] if parts else text)
    seen = _seen(PRIVATE, turn)
    assert "450" not in seen and "ledger" not in seen
    assert "what is this?" in seen and "Conversation info" in seen


@pytest.mark.parametrize("form", FORMS)
def test_a_ledger_command_sent_as_a_reply_is_dropped_from_history(form):
    assert _seen(_user(FORMS[form] + "/ledger add 9 expense acme")) == "[]"


def test_an_ordinary_quote_is_kept():
    text = FORMS["reply"].replace(
        "[ledger] *December* income acme $450.00", "The bins go out on Tuesday."
    )
    assert "bins go out" in _seen(PRIVATE, ASIDE, _user(text + "which bins?"))


def test_a_window_loses_only_its_private_lines():
    line = "#39 2026-12-30 02:49:00 UTC Al: when do the bins go out?\n#40 "
    seen = _seen(_user(FORMS["window"].replace("#40 ", line, 1) + "and now?"))
    assert "when do the bins" in seen
    assert "/ledger" not in seen and "450" not in seen


def test_a_part_of_a_private_reply_is_known_by_the_reply_itself():
    """A quote of a few selected words has no marker. Telegram also shows the
    text without the Markdown the reply was sent with."""
    text = FORMS["quote"].replace("income acme $450.00", "December income acme")
    assert "acme" not in _seen(PRIVATE, _user(text + "why?"))


def test_a_later_piece_of_a_long_private_reply_is_known_in_every_form():
    """Telegram splits a long reply; only its first message has the marker."""
    whole = {"role": "assistant", "content": PRIVATE["content"] + "income zed 77.00"}
    for form in ("reply", "chain_only", "window", "history"):
        text = FORMS[form].replace("[ledger] *December* income acme $450.00", "@")
        text = text.replace("[ledger]\\n\\n*December*\\nincome acme $450.00\\n", "@")
        assert "@" in text
        text = text.replace("@", "income zed 77.00")
        assert "zed" not in _seen(whole, _user(text + "why?")), form


def test_messages_queued_into_one_turn_are_all_cleaned():
    text = f"Queued #1 context:\n{FORMS['reply']}one\n\n{FORMS['window']}two"
    seen = _seen(_user(text))
    assert "450" not in seen and "one" in seen and "two" in seen


def test_a_summary_request_holds_no_private_turn():
    """OpenClaw packs the whole conversation into one user message when it
    shortens a session, private replies included."""
    seen = _seen(_user([{"type": "text", "text": SUMMARY}]))
    assert "450" not in seen and "ledger month" not in seen
    for kept in (
        "what is a ledger?",
        "A book of accounts.",
        "what is this?",
        "I cannot see it.",
        "thanks",
        "Create a structured summary.",
    ):
        assert kept in seen


@pytest.mark.parametrize(
    "sent",
    [
        "[Sun 2026-11-15 22:21 UTC] /ledger add 77 income zed",
        "[cron:ab12 books] /ledger add 77 income zed",
        "/ledger add 77 income zed\n\nRuntime: agent=main | session=x",
        FORMS["reply"] + "[Sun 2026-11-15 22:21 UTC] /ledger add 77 income zed",
    ],
    ids=["timestamp", "automation", "runtime line", "reply and timestamp"],
)
def test_a_summary_drops_a_command_whatever_openclaw_put_around_it(sent):
    text = SUMMARY.replace("[User]: thanks", f"[User]: {sent}\n\n[User]: thanks")
    seen = _seen(_user(text))
    assert "zed" not in seen and "thanks" in seen


@pytest.mark.parametrize("old", ["/ledger month", "/task buy milk", "!paid hi"])
def test_an_old_command_in_a_summary_request_is_not_run(old):
    """A /ledger line anywhere used to answer the whole request, so OpenClaw
    stored the usage text as the summary of the session."""
    text = SUMMARY.replace("[User]: thanks", f"[User]: {old}")
    turns = [_user(text)]
    assert llm_proxy._get_last_user_message(turns) == ""
    assert llm_proxy._detect_tier_hint(turns) is None


def test_text_that_only_looks_like_an_envelope_stays():
    for text in (
        "Current message:\nhello",
        "note: ⟦openclaw⟧\nhello",
        "tell me about [Replying to: x]",
    ):
        assert openclaw_envelope.strip(text) == text


@pytest.mark.parametrize(
    "text",
    [
        'Current message:\n[Replying to: "' + "\\" * 50_000,
        "x: ⟦openclaw:ctx⟧\n" + "a\n" * 10_000,
        "<conversation>\n" + "\n\n[User]: x" * 20_000 + "\n</conversation>",
    ],
    ids=["quote", "window", "summary"],
)
def test_long_input_is_read_quickly(text):
    start = time.perf_counter()
    llm_proxy._forwardable_history([_user(text)])
    assert time.perf_counter() - start < 2
