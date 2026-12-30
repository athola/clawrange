"""Checks on a model's reply text: strip invented tool calls, spot garbled
text and deferrals.

Pure text functions with no state. Imports nothing from the service.
"""

import re

# ─── Response Sanitization ────────────────────────────────────────

# Tool keywords the model commonly hallucinates. The second group are also
# ordinary words (and <search> is an HTML element), so prose may hold them.
_TOOL_ONLY_WORDS = (
    r"exec|web_search|web_fetch|web_browse|tool_call|function_call|subagents?"
)
_ORDINARY_TOOL_WORDS = r"cron|write|read|edit|search|browse"
_TOOL_KEYWORDS = rf"{_TOOL_ONLY_WORDS}|{_ORDINARY_TOOL_WORDS}"

# Closed blocks: [[keyword ... ]] or [[keyword ... [/keyword]]
_CLOSED_TOOL_BLOCK = re.compile(
    rf"\[\[(?:{_TOOL_KEYWORDS})\b[\s\S]*?(?:\]\]|\[/\w+\]\]?)",
    re.IGNORECASE,
)
# Unclosed blocks: [[keyword ... (runs to end of string)
_UNCLOSED_TOOL_BLOCK = re.compile(
    rf"\[\[(?:{_TOOL_KEYWORDS})\b[\s\S]*$",
    re.IGNORECASE,
)
# Orphaned inner tags: [command]...[/command], [query]...[/query], etc.
_INNER_TAG = re.compile(
    r"\[(?:command|query|filename|content|action)(?:=[^\]]*)?\]"
    r"[\s\S]*?"
    r"\[/(?:command|query|filename|content|action)\]",
    re.IGNORECASE,
)


# XML-style hallucinated tool tags: <exec command="..."></exec>,
# <tool_call>...</tool_call>,
# and colon-suffixed variants like <tool_call:paste>...</tool_call:paste> that free-tier
# models invent when they get OpenAI tool schemas but the upstream doesn't support
# function calling. Alternation keeps the two cases distinct so backref groups stay
# populated — Python's (?P=name) backrefs require the group to have participated.
_XML_TOOL_TAG_NAMES = (
    r"exec|tool_call|function_call|search|browse|cron|write|read|subagents?"
)
# A tag right after a backtick is being quoted, not called.
_NOT_QUOTED = rf"(?!(?<=`)<(?:{_ORDINARY_TOOL_WORDS})\b)"
_XML_TOOL_TAG = re.compile(
    rf"{_NOT_QUOTED}<(?P<n1>{_XML_TOOL_TAG_NAMES}):(?P<sx>\w+)\b[^>]*>"
    r"[\s\S]*?"
    r"</(?P=n1):(?P=sx)>"
    r"|"
    rf"{_NOT_QUOTED}<(?P<n2>{_XML_TOOL_TAG_NAMES})\b[^>]*>"
    r"[\s\S]*?"
    r"</(?P=n2)>",
    re.IGNORECASE,
)
# Self-closing XML tags: <exec command="..."/> and <tool_call:paste .../> variants
_XML_SELF_CLOSING = re.compile(
    rf"{_NOT_QUOTED}<(?:{_XML_TOOL_TAG_NAMES})(?::\w+)?\b[^/<]*/\s*>",
    re.IGNORECASE,
)
# Unclosed XML tool tags: <exec ...> or <exec ... (runs to end of string).
# An ordinary word is cut only when it looks like a call: an attribute
# follows, content sits right against the ">", or the text ends there.
# "the <search> element" and "a <search element" are prose.
_XML_UNCLOSED_TAG = re.compile(
    rf"(?:<(?:{_TOOL_ONLY_WORDS})\b"
    rf"|{_NOT_QUOTED}<(?:{_ORDINARY_TOOL_WORDS})\b(?::\w+)?"
    r"(?=\s+[\w-]+\s*=|\s*>(?![ \t,.;:)])|\s*$))"
    r"[\s\S]*$",
    re.IGNORECASE,
)
# Hallucinated metadata tags: <session_status>...</session_status>,
# <system>...</system>, etc.
_XML_META_TAG = re.compile(
    r"<(?:session_status|system_status|thinking|internal_monologue)\b[^>]*>"
    r"[\s\S]*?"
    r"</(?:session_status|system_status|thinking|internal_monologue)>",
    re.IGNORECASE,
)


def _sanitize_response(text: str) -> str:
    """Strip hallucinated tool-call blocks from LLM output."""
    cleaned = _CLOSED_TOOL_BLOCK.sub("", text)
    cleaned = _UNCLOSED_TOOL_BLOCK.sub("", cleaned)
    cleaned = _INNER_TAG.sub("", cleaned)
    cleaned = _XML_TOOL_TAG.sub("", cleaned)
    cleaned = _XML_SELF_CLOSING.sub("", cleaned)
    cleaned = _XML_UNCLOSED_TAG.sub("", cleaned)
    cleaned = _XML_META_TAG.sub("", cleaned)
    # Collapse excessive blank lines left by removals
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# Text that needs no spaces: URLs, and the scripts written without them
# (Thai, Lao, Tibetan, Burmese, Khmer, Japanese and Chinese, with their
# punctuation and full-width forms), and hashes, keys and tokens: 32 or more
# such characters with a digit and no long run of lowercase, as words have.
_SPACELESS_TEXT = re.compile(
    r"https?://\S+"
    r"|(?<![A-Za-z0-9+/=_-])(?=[A-Za-z+/=_-]*[0-9])"
    r"(?![A-Za-z0-9+/=_-]*[a-z]{15})[A-Za-z0-9+/=_-]{32,}"
    r"|[\u0e00-\u0fff\u1000-\u109f\u1780-\u17ff\u3000-\u30ff\u3400-\u9fff"
    r"\uf900-\ufaff\uff00-\uffef\U00020000-\U0003ffff]+"
)


def _is_garbled(text: str) -> bool:
    """Detect responses with missing spaces (common GLM tokenization issue).

    Normal English has ~15-20% spaces. Below 5% on a 50+ char response is
    garbled. Each run that needs no spaces counts as one space.
    """
    text = _SPACELESS_TEXT.sub(" ", text)
    if len(text) < 50:
        return False
    return text.count(" ") / len(text) < 0.05


# ── Non-answer detection ────────────────────────────────────────
#
# Free models hallucinate agent behavior — they promise to "research",
# "read files", "do startup" instead of answering.
#
# Detection counts how many DEFERRAL SIGNALS appear in a short response.
# Each signal is a compiled regex that handles verb conjugation
# (read/reading, load/loading, etc.). 3+ signals = non-answer, but only when
# one of them is a promise in the first person: "first restart the router,
# then check the config" is an answer.

_PROMISE_SIGNALS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\blet me\b(?!\s+know\b)",
        r"\bi['’]ll\b",
        r"\bi (?:need|have|want) to\b",
        r"\bbefore i\b",
    )
]
_DEFERRAL_SIGNALS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        # Deferral structure
        r"\bhold on\b",
        # Agent actions (with conjugation)
        r"\bstartup\b",
        r"\bstart(?:ing)?\s+(?:up|by|with)\b",
        r"\bresearch",
        r"\bread(?:ing)?\s+(?:my|the|some|required)\b",
        r"\bload(?:ing)?\s+(?:my|the)\b",
        r"\bcatch(?:ing)?\s+up\b",
        r"\binitializ",
        r"\bboot",
        r"\bunderstand(?:ing)?\s+(?:my|the|who|your)\b",
        r"\bprepare?\b",
        r"\bgather(?:ing)?\b",
        # Agent objects
        r"\bcontext\b",
        r"\b(?:config|configuration)\b",
        r"\bidentity\b",
        # Meta qualifiers (padding without substance)
        r"\bproperly\b",
        r"\bthorough(?:ly)?\b",
        r"\bcarefully\b",
        r"\b(?:real|right|good|proper)\s+answer\b",
    )
]

# Customer-facing actions exempt a response from non-answer detection
_CUSTOMER_ACTIONS = re.compile(
    r"call you|reach out|connect you|send you|text you|"
    r"schedule|appointment|come by|visit the lot",
    re.IGNORECASE,
)


def _is_non_answer(text: str) -> bool:
    """Detect short responses where the model defers instead of answering.

    Counts deferral signal matches (compiled regexes that handle verb
    conjugation). 3+ signals, a first-person promise among them, in a
    response under 300 chars with no customer-facing action = non-answer.
    """
    if len(text) > 300:
        return False
    if _CUSTOMER_ACTIONS.search(text):
        return False
    promises = sum(1 for signal in _PROMISE_SIGNALS if signal.search(text))
    if not promises:
        return False
    return promises + sum(1 for s in _DEFERRAL_SIGNALS if s.search(text)) >= 3
