"""What OpenClaw puts in front of a Telegram message, as it really writes it.

``fixtures/openclaw/context-2026.11.6.json`` is the output of OpenClaw 2026.11.6's
own functions (``buildInboundUserContextPrefix`` and the summary serializer)
for invented messages; ``context.mjs`` beside it prints it. Each value ends
where the user's text begins, except ``stored``, ``summary`` and
``unanswered``.
"""

import json
import time
from pathlib import Path

import pytest

import auth
import llm
import llm_proxy
import openclaw_envelope
from ledger import LEDGER_REPLY_MARKER
from tests.helpers import ok_reply

GOOD = {"Authorization": "Bearer t"}

FORMS = json.loads(
    (Path(__file__).parent / "fixtures/openclaw/context-2026.11.6.json").read_text()
)
SUMMARY = FORMS.pop("summary")
# A summary OpenClaw stored without a model, replayed at the head of every turn.
STORED = FORMS.pop("stored")
# A message that got no answer (OpenClaw restarted, say), put in front of the
# next one; the second is the same for a message no person sent.
UNANSWERED = [FORMS.pop("unanswered"), FORMS.pop("unanswered_internal")]
PRIVATE = {
    "role": "assistant",
    "content": f"{LEDGER_REPLY_MARKER}\n\n*December*\nincome acme $450.00\n",
}
ASIDE = {"role": "assistant", "content": "The bins go out on Tuesday."}


TOLD = "/ledger add 5000 income acme-corp"
ADVICE = "To put milk on your list, send this as its own message:\n/shop milk"
ALERT = "Porch camera (camera.porch_cam) has been unavailable for 30+ min"


def _reply_to(body: str) -> str:
    """What stands in front of a Telegram reply to ``body``."""
    quoted = '"[ledger] *December* income acme $450.00"'
    assert quoted in FORMS["reply"]
    return FORMS["reply"].replace(quoted, json.dumps(body))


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
        "Update the existing structured summary",
    ):
        assert kept in seen
    # Every message that stays keeps its own metadata: only the ids are there.
    assert seen.count("Conversation info") == 3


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


def test_a_stored_summary_repeats_no_private_message():
    """It carries the user's last request as a JSON string, quote included."""
    seen = _seen(_user(STORED), _user("and now?"))
    assert "450" not in seen and "/ledger" not in seen
    assert "what is this?" in seen and "Latest unresolved user request" in seen


@pytest.mark.parametrize(
    "label", ["Latest user request context: ", "## Latest user request context\n"]
)
def test_the_other_labels_of_a_repeated_request(label):
    """Read from OpenClaw's compaction safeguard, not produced by running it."""
    asked = FORMS["reply"] + "what is this?"
    seen = _seen(_user(STORED + "\n\n" + label + json.dumps(asked)))
    assert "450" not in seen


@pytest.mark.parametrize("cut", [8, 20, 60])
def test_a_trimmed_repeat_that_cannot_be_read_is_hidden(cut):
    """OpenClaw cuts the middle out of long messages, so a quote may never
    close. What still shows a private marker is left out whole."""
    at = FORMS["reply"].index("[ledger]") + cut
    text = FORMS["reply"][:at] + "\n\n[... 900 characters omitted ...]\n\nend"
    assert "[ledger]" in text
    entry = SUMMARY.replace("[User]: thanks", f"[User]: {text}")
    assert "[ledger]" not in _seen(_user(entry))
    stored = f"{STORED}\n\nLatest user request context: {json.dumps(text)}"
    assert "[ledger]" not in _seen(_user(stored))


@pytest.fixture
def provider(monkeypatch):
    """Every body a provider is sent."""
    bodies: list[dict] = []

    async def fake(name, models, body, *args, **kwargs):
        bodies.append(body)
        return ok_reply("It is a reply from earlier.")

    monkeypatch.setattr(llm, "_call_provider", fake)
    monkeypatch.setattr(auth, "PROXY_AUTH_TOKEN", "t")
    monkeypatch.setenv("CLAUDE_BRIDGE_TOKEN", "k")
    return bodies


def _post(client, *messages: dict):
    return client.post(
        "/v1/chat/completions", json={"messages": list(messages)}, headers=GOOD
    )


@pytest.mark.parametrize("form", FORMS)
def test_the_chat_route_keeps_a_quoted_ledger_from_provider_and_log(
    client, provider, caplog, capsys, form
):
    caplog.set_level("DEBUG")
    turn = _user(FORMS[form] + "what is this? !sub")
    assert _post(client, _user(STORED), PRIVATE, turn).status_code == 200
    out = capsys.readouterr()
    everything = json.dumps(provider) + caplog.text + out.out + out.err
    assert provider and "what is this?" in json.dumps(provider)
    assert "450" not in everything and "acme" not in everything
    assert "tier hint detected: claude-sub" in out.out


@pytest.mark.parametrize(
    ("body", "secret"),
    [
        ("$450.00", "450"),
        ("[Sun 2026-11-15 22:21 UTC] /ledger add 77 income zed", "zed"),
        ("5000 income acme-corp", "acme-corp"),
        ("/todo surprise party for Dana", "Dana"),
        ("/home porch", "porch"),
    ],
    ids=["amount", "timestamp", "part of a command", "todo", "home"],
)
def test_no_quote_carries_private_text_to_a_provider(client, provider, body, secret):
    turn = _user(_reply_to(body) + "what is this?")
    assert _post(client, _user(TOLD), PRIVATE, turn).status_code == 200
    sent = json.dumps(provider)
    assert provider and "what is this?" in sent and secret not in sent


OPENINGS = {
    "session": STORED,
    "branch": "The following is a summary of a branch that this conversation came "
    "back from:\n<summary>\n## Goal\n- Fix the fence\n</summary>",
}


@pytest.mark.parametrize("last", ["!paid", "/task buy milk", "/ledger month"])
@pytest.mark.parametrize("opening", OPENINGS)
def test_a_stored_summary_as_newest_message_is_no_command(
    client, provider, brain_db, opening, last
):
    """It picks no tier, runs nothing, and is sent without its private lines."""
    text = f"{OPENINGS[opening]}\n\nThe user then sent:\n{last}"
    assert llm_proxy._get_last_user_message([_user(text)]) == ""
    assert llm_proxy._detect_tier_hint([_user(text)]) is None
    before = brain_db.list_tasks()
    assert _post(client, _user(text)).status_code == 200
    sent = json.dumps(provider)
    assert "summary" in sent and "The user then sent" in sent
    assert "/ledger month" not in sent
    assert brain_db.list_tasks() == before


def test_a_stored_summary_loses_private_lines_only():
    text = (
        f"{OPENINGS['branch']}\n\n## Notes\n- /ledger add 450 income acme\n"
        "- Bins go out on Tuesday\n- [ledger]\n\nincome acme $450.00\n## Next\n- Paint"
    )
    seen = _seen(_user(text))
    assert "acme" not in seen and "[ledger]" not in seen
    assert "fence" in seen and "Tuesday" in seen and "## Next" in seen
    assert "Paint" in seen


@pytest.mark.parametrize(
    "advice",
    [
        ADVICE,
        "Log it like this:\n/ledger add 20 expense acme",
        "You can send:\n/todo\nto see both lists.",
    ],
    ids=["shop", "ledger", "todo"],
)
def test_advice_that_shows_a_command_stays(advice):
    """The assistant may explain a command; only the user can send one."""
    turn = {"role": "assistant", "content": advice}
    seen = llm_proxy._forwardable_history([turn, _user(_reply_to(advice) + "why?")])
    assert seen[0] == turn
    assert json.dumps(advice) in seen[1]["content"]
    entry = SUMMARY.replace("[Assistant]: I cannot see it.", f"[Assistant]: {advice}")
    assert json.dumps(advice)[1:-1] in _seen(_user(entry))
    quoted = entry.replace("[User]: thanks", f"[User]: {_reply_to(advice)}why?")
    assert _seen(_user(quoted)).count(json.dumps(json.dumps(advice))[3:-3]) == 1


def test_a_command_of_the_users_is_hidden_though_advice_looks_like_it():
    turns = [{"role": "assistant", "content": ADVICE}, _user("/shop eggs and flour")]
    seen = _seen(*turns, _user(_reply_to("/shop eggs and flour") + "why?"))
    assert "eggs" not in seen and "/shop milk" in seen


@pytest.fixture
def alert_log(brain_db):
    """The homelab messages in the alert log, one of them only summed up."""
    brain_db.upsert_schedule("house-daily", "House", "homelab_report", "0 8 * * *", {})
    brain_db.record_alert("homelab_watch", ALERT, True)
    brain_db.record_alert(
        "house-daily", "*Homelab*\n- Attic fan: off\n- [Boiler](http://x): 61", True
    )
    brain_db.record_alert(
        "catch-up", "Catch-up: 1\n- 08:00, house-daily: Garage door open", True
    )
    brain_db.record_alert("reddit-daily", "A thread about sourdough starters", True)
    return brain_db


@pytest.mark.parametrize(
    ("quoted", "secret"),
    [
        (ALERT, "orch"),
        ("camera.porch_cam", "porch"),
        ("Homelab\n- Attic fan: off", "Attic"),
        ("Catch-up: 1\n- 08:00, house-daily: Garage door open", "Garage"),
        ("[homelab] Confirm light.turn_on on light.den", "den"),
    ],
    ids=["watch", "part", "report", "catch-up", "code"],
)
def test_a_reply_to_a_homelab_alert_hides_the_alert(
    client, provider, alert_log, quoted, secret
):
    for form in (_reply_to(quoted), FORMS["window"].replace("/ledger month", quoted)):
        provider.clear()
        assert _post(client, _user(form + "what is this?")).status_code == 200
        sent = json.dumps(provider)
        assert "what is this?" in sent and secret not in sent


@pytest.mark.parametrize("quoted", ["A thread about sourdough starters", "off", "yes"])
def test_other_alerts_and_short_quotes_stay_with_homelab_alerts(
    client, provider, alert_log, quoted
):
    alert_log.record_alert("homelab", "Eyes off the yesterday list", True)
    assert _post(client, _user(_reply_to(quoted) + "more?")).status_code == 200
    assert f'Replying to: \\"{quoted}' in json.dumps(provider)


PASTES = {
    "ledger": "[ledger]\n\n*December*\nincome acme $450.00",
    "one line": "look: [ledger] December #12 income acme $450.00",
    "home": "[homelab]\nPorch camera: off",
    "alert": ALERT,
    "alert and question": f"{ALERT}\nwhat is this?",
}


@pytest.mark.parametrize("parts", [False, True], ids=["text", "parts"])
@pytest.mark.parametrize("paste", PASTES)
def test_a_private_reply_sent_on_is_refused_and_leaves_the_history(
    client, provider, alert_log, paste, parts
):
    """Forwarded or pasted, it is the user's own message."""
    text = PASTES[paste]
    turn = _user([{"type": "text", "text": text}] if parts else text)
    reply = _post(client, turn).json()["choices"][0]["message"]
    assert "private message" in reply["content"] and provider == []
    assert _post(client, turn, reply, _user("and the bins?")).status_code == 200
    sent = json.dumps(provider)
    assert "and the bins?" in sent
    assert not any(word in sent for word in ("acme", "orch", "private message"))
    entry = SUMMARY.replace("[User]: thanks", f"[User]: {text}\n\n[User]: thanks")
    provider.clear()
    assert _post(client, _user(entry)).status_code == 200
    assert "thanks" in json.dumps(provider)
    assert not any(word in json.dumps(provider) for word in ("acme", "orch"))


def test_a_task_never_stores_a_private_reply(client, provider, brain_db):
    """A worker hands the text of a task to a model."""
    before = brain_db.list_tasks()
    text = "/task look into this\n[ledger]\nincome acme $450.00"
    assert "private message" in _post(client, _user(text)).text
    assert brain_db.list_tasks() == before


def test_a_private_quote_among_queued_messages_does_not_refuse_them(client, provider):
    text = f"Queued #1\nhi\n\nQueued #2\n{FORMS['reply']}what is this?"
    assert _post(client, _user(text)).status_code == 200
    sent = json.dumps(provider)
    assert "what is this?" in sent and "450" not in sent


@pytest.mark.parametrize(
    "text",
    [
        "what does [ledger] mean?",
        "is the porch camera any good?",
        "camera",
        "how do I keep a ledger for 2026?",
    ],
)
def test_an_ordinary_question_near_a_private_subject_is_answered(
    client, provider, alert_log, text
):
    assert _post(client, _user(text)).status_code == 200
    assert text in json.dumps(provider)


def test_a_command_in_a_later_text_part_is_dropped():
    parts = [{"type": "text", "text": t} for t in ("note", "/ledger add 9 income acme")]
    assert _seen(_user(parts)) == "[]"


def test_a_text_part_without_text_is_read(client, provider):
    parts = [{"type": "text", "text": None}, {"type": "text", "text": "hello there"}]
    assert llm_proxy._get_last_user_message([_user(parts)]) == "hello there"
    assert _post(client, _user(parts)).status_code == 200
    assert "hello there" in json.dumps(provider)


def test_the_runtime_context_loses_its_private_lines():
    """The heading is OpenClaw's; how it lists the inputs is assumed."""
    text = (
        "OpenClaw runtime context:\n## Temporal context\n- Now: Wednesday\n"
        "## Interrupted inputs\n- /ledger add 450 income acme\n"
        "- /todo call the clinic\n- paint the fence\n"
    )
    seen = _seen(_user("hello"), _user(text))
    assert "acme" not in seen and "clinic" not in seen
    assert "Wednesday" in seen and "paint the fence" in seen


QUEUED = (
    "[Queued messages while agent was busy]\n\n---\nQueued #1 (from Al)\n"
    "/todo call the clinic\n\n---\nQueued #2 (from Al)\nwhen do the bins go out?"
)


@pytest.mark.parametrize("command", ["/todo call the clinic", "/home clinic"])
def test_a_command_among_queued_messages_is_refused_not_forwarded(
    client, provider, command
):
    """The layout of OpenClaw's buildCollectItemPrefix. Telegram messages are
    never collected like this, those of other channels are."""
    turn = _user(QUEUED.replace("/todo call the clinic", command))
    reply = _post(client, turn).json()["choices"][0]["message"]
    assert "own message" in reply["content"] and provider == []
    assert _post(client, turn, reply, _user("well?")).status_code == 200
    sent = json.dumps(provider)
    assert "clinic" not in sent and "when do the bins" in sent


def _unanswered(form: str, old: str, new: str) -> dict:
    return _user(form.replace("OLD MESSAGE", old).replace("NEW MESSAGE", new))


@pytest.mark.parametrize("form", UNANSWERED, ids=["user", "internal"])
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("/todo call the clinic", "when do the bins go out?"),
        ("/home clinic", "when do the bins go out?"),
        ("/todo\nmilk\n\ncall the clinic", "when do the bins go out?"),
        ("when do the bins go out?", "/todo call the clinic"),
        ("when do the bins go out?\n\nand the glass?", "/shop\nmilk\nclinic"),
    ],
)
def test_a_command_beside_an_unanswered_message_is_refused(
    client, provider, form, old, new
):
    turn = _unanswered(form, old, new)
    reply = _post(client, turn).json()["choices"][0]["message"]
    assert "own message" in reply["content"] and provider == []
    assert _post(client, turn, reply, _user("well?")).status_code == 200
    assert "clinic" not in json.dumps(provider)


@pytest.mark.parametrize("form", UNANSWERED, ids=["user", "internal"])
def test_a_ledger_command_beside_an_unanswered_message_stays_here(
    client, provider, form
):
    for old, new in ((TOLD, "hello"), ("hello", TOLD)):
        assert _post(client, _unanswered(form, old, new)).status_code == 200
    assert provider == []


@pytest.mark.parametrize("form", UNANSWERED, ids=["user", "internal"])
def test_ordinary_messages_beside_an_unanswered_one_are_answered(
    client, provider, form
):
    turn = _unanswered(form, "is it cold?\n\nand wet?", "what about /etc/hosts?")
    assert _post(client, turn).status_code == 200
    sent = json.dumps(provider)
    assert "and wet?" in sent and "/etc/hosts" in sent


def test_an_unanswered_reply_to_a_private_message_loses_its_quote(client, provider):
    turn = _unanswered(UNANSWERED[0], FORMS["reply"] + "what is this?", "hello?")
    assert _post(client, turn).status_code == 200
    sent = json.dumps(provider)
    assert "what is this?" in sent and "450" not in sent


def test_a_pasted_list_as_last_queued_message_is_refused(client, provider):
    turn = _user("Queued #1\nhello\n\nQueued #2\n/todo\nmilk\ncall the clinic")
    assert "own message" in _post(client, turn).text
    assert provider == []


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("command", ["/tier", "/ledger month", "/task list"])
def test_the_chat_route_answers_a_command_sent_as_a_reply(
    client, provider, form, command
):
    assert _post(client, PRIVATE, _user(FORMS[form] + command)).status_code == 200
    assert provider == []


def test_a_summary_request_reaches_the_provider(client, provider):
    assert _post(client, _user(SUMMARY)).status_code == 200
    assert "450" not in json.dumps(provider)
    assert "structured summary" in json.dumps(provider)


def test_a_long_session_with_many_private_replies_is_read_quickly():
    """One worker serves everything, and this runs on its event loop."""
    ledger = PRIVATE["content"] + "income zed $12.00 a longer note here\n" * 60
    turns = []
    for i in range(100):
        turns += [
            _user(FORMS["window"] + f"question {i}"),
            {"role": "assistant", "content": f"answer {i} " * 40},
            {"role": "assistant", "content": ledger + str(i)},
        ]
    start = time.perf_counter()
    llm_proxy._forwardable_history(turns)
    assert time.perf_counter() - start < 2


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
        "x" + "\n" * 50_000 + "y",
        "x: ⟦openclaw:ctx⟧\n```json\n{\n" * 4_000,
        "[ledger] " * 10_000,
        "Queued #1\n" * 10_000,
        UNANSWERED[0].split("\n")[0] + "\n" + "\n\n/" * 20_000,
        (UNANSWERED[0].split("\n")[0] + "\nx\n\n") * 3_000,
    ],
    ids=[
        "quote",
        "window",
        "summary",
        "line breaks",
        "blocks",
        "markers",
        "queue",
        "starts",
        "earlier",
    ],
)
def test_long_input_is_read_quickly(text):
    start = time.perf_counter()
    llm_proxy._forwardable_history([_user(text)])
    assert time.perf_counter() - start < 2
