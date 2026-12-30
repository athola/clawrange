"""Telegram notification module — sends alerts to a single authorized chat.

Every message workflows sends with `notify` or `notify_long` is also
handed to the alert sink (the brain's `alerts` table, registered at
startup), whether or not Telegram took it, so the Claude connector can
show the same alerts (TR-030). OpenClaw's own Telegram replies are not
recorded. `notify_private` (or any send inside a `private()` block) is
never recorded, for text that must reach Telegram only, such as a homelab
confirmation code.
"""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import httpx

from errors import describe

logger = logging.getLogger("clawrange.telegram")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

# Telegram rejects a sendMessage body over 4096 UTF-16 units (text_units);
# stay a little under so an ellipsis never tips a chunk over the edge.
MAX_CHARS = 4000

# Bot API timeouts: message sends, and the fire-and-forget typing/delete calls.
SEND_TIMEOUT_S = 10.0
QUICK_TIMEOUT_S = 5.0

# Records one sent message: (source, text, delivered). Set at startup.
AlertSink = Callable[[str, str, bool], None]
_alert_sink: AlertSink | None = None
# Who is sending: a schedule id, "heartbeat", "watchdog"... Set by callers
# with `alert_source`, so no send call needs a new argument.
_alert_source: ContextVar[str] = ContextVar("alert_source", default="")
# True while a send must not be recorded: inside notify_long (it records
# the whole report once) and inside a private() block.
_unrecorded: ContextVar[bool] = ContextVar("alert_unrecorded", default=False)
# What the alert log stores instead of the text sent, when that text carries
# something that changes between tries (the digest header's item count).
_recorded_as: ContextVar[str | None] = ContextVar("alert_recorded_as", default=None)


def set_alert_sink(sink: AlertSink | None) -> None:
    """Where sent messages are recorded; None stops recording."""
    global _alert_sink
    _alert_sink = sink


@contextmanager
def alert_source(name: str) -> Iterator[None]:
    """Name the sender of every alert sent inside this block."""
    token = _alert_source.set(name)
    try:
        yield
    finally:
        _alert_source.reset(token)


@contextmanager
def recorded_as(text: str) -> Iterator[None]:
    """Log messages sent inside this block as ``text``.

    The log takes a second try as the same alert only when its text is the
    same, so the part that changes between tries stays out of it."""
    token = _recorded_as.set(text)
    try:
        yield
    finally:
        _recorded_as.reset(token)


async def _record(text: str, delivered: bool) -> None:
    """Hand one sent message to the sink. Never raises: a broken log must
    not stop an alert from reaching Telegram or its caller. The sink is a
    sqlite write, so it runs in a worker thread, off the event loop."""
    sink = _alert_sink
    if sink is None:
        return
    try:
        await asyncio.to_thread(sink, _alert_source.get() or "other", text, delivered)
    except Exception:
        logger.exception("alert log: could not record a message")


async def _call(
    method: str, payload: dict, timeout: float = SEND_TIMEOUT_S
) -> httpx.Response | None:
    """POST one Bot API method. None when unconfigured or on network error."""
    if not BOT_TOKEN or not CHAT_ID:
        return None
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.post(
                f"{API_BASE}/{method}", json={"chat_id": CHAT_ID, **payload}
            )
    except httpx.HTTPError as exc:
        logger.warning("Telegram %s failed: %s", method, describe(exc))
        return None


async def notify(text: str) -> bool:
    """Send a message to the configured Telegram chat, and record it.

    The message is recorded in the alert log whether or not Telegram took
    it (see `notify_private` for text that must not be).
    Returns True on success, False on failure (never raises).
    Tries Markdown parse mode first; on a 400 "can't parse entities"
    error (which happens when post titles contain unbalanced
    underscores, asterisks, or brackets — common in Reddit titles),
    retries as plain text. URLs auto-linkify in plain mode anyway.
    """
    delivered = await _send(text)
    if not _unrecorded.get():
        await _record(_recorded_as.get() or text, delivered)
    return delivered


@contextmanager
def private() -> Iterator[None]:
    """Keep every message sent inside this block out of the alert log.

    For secrets whose point is that they reach Telegram alone, such as a
    homelab confirmation code: the connector reads the log, so a recorded
    code could be confirmed without Telegram (TR-018).
    """
    token = _unrecorded.set(True)
    try:
        yield
    finally:
        _unrecorded.reset(token)


async def notify_private(text: str) -> bool:
    """Send a message to Telegram only, never to the alert log."""
    with private():
        return await notify(text)


async def notify_if_up(text: str) -> bool:
    """Send plain text, and record it only if Telegram took it.

    For a sender that keeps trying until it gets through: each failed try
    would otherwise add to the undelivered alerts it is there to clear.
    """
    r = await _call("sendMessage", {"text": text})
    if r is None or not r.is_success:
        if r is not None:
            logger.error("Telegram API error: %s %s", r.status_code, r.text)
        return False
    await _record(text, True)
    return True


async def _send(text: str) -> bool:
    """Deliver one message to Telegram: Markdown, then plain on a parse error."""
    if not BOT_TOKEN or not CHAT_ID:
        logger.warning("Telegram not configured — skipping notification")
        return False

    r = await _call("sendMessage", {"text": text, "parse_mode": "Markdown"})
    if r is None:
        return False
    if r.is_success:
        return True
    # Markdown parse failure -> retry as plain text. Telegram auto-detects
    # URLs in plain mode, so links stay clickable; only bold is lost.
    if r.status_code == 400 and "parse" in r.text.lower():
        logger.warning("Telegram Markdown rejected (parse error), retrying plain")
        r2 = await _call("sendMessage", {"text": text})
        if r2 is not None and r2.is_success:
            return True
        if r2 is not None:
            logger.error("Telegram plain retry failed: %s %s", r2.status_code, r2.text)
        return False
    logger.error("Telegram API error: %s %s", r.status_code, r.text)
    return False


def text_units(text: str) -> int:
    """Length as Telegram counts it: UTF-16 units, so most emoji are two."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _fitting(text: str, limit: int) -> int:
    """How many leading characters of ``text`` fit in ``limit`` units."""
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit:
            return i
    return len(text)


def split_text(text: str, limit: int = MAX_CHARS) -> list[str]:
    """Split a long report into chunks of at most ``limit`` UTF-16 units.

    Packs whole paragraphs, then whole lines, so a `[title](url)` line is
    never cut in half. Only a single line longer than `limit` is hard-split,
    at a word boundary when it has one.
    """
    if text_units(text) <= limit:
        return [text]

    pieces: list[str] = []
    for line in text.split("\n"):
        while (end := _fitting(line, limit)) < len(line):
            cut = line.rfind(" ", 0, end)
            if cut <= 0:
                cut = end
            pieces.append(line[:cut].rstrip())
            line = line[cut:].lstrip()
        pieces.append(line)

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        candidate = f"{current}\n{piece}" if current else piece
        if text_units(candidate) <= limit:
            current = candidate
            continue
        if current.strip():
            chunks.append(current.strip("\n"))
        current = piece
    if current.strip():
        chunks.append(current.strip("\n"))
    return chunks


def split_sentences(text: str, limit: int = MAX_CHARS) -> list[str]:
    """Split prose (one over-long digest item) into sendable parts.

    Unlike split_text, which packs whole lines so a Markdown link is never
    cut, this cuts long running text at sentence ends.

    Cuts preferentially after a sentence terminator or newline, then at a
    word boundary, hard-cutting only when the item has neither. Continuation
    parts carry an ellipsis prefix so a burst of messages reads as one item
    flowing on rather than unrelated entries.
    """
    if text_units(text) <= limit:
        return [text]
    parts: list[str] = []
    rest = text
    while rest:
        end = _fitting(rest, limit)
        if end == len(rest):
            parts.append(rest)
            break
        head = rest[:end]
        cut = max(
            head.rfind(". "), head.rfind("! "), head.rfind("? "), head.rfind("\n")
        )
        if cut < end // 2:
            cut = head.rfind(" ")
        if cut <= 0:
            cut = end - 1
        parts.append(rest[: cut + 1].rstrip())
        rest = rest[cut + 1 :].lstrip()
    # Exactly one marker on every continuation part.
    return [parts[0], *("… " + p for p in parts[1:])]


def _missing_text(missing: list[tuple[int, str]], total: int) -> str:
    """The alert-log row for the parts of a report that did not arrive.

    The catch-up summary quotes only the start of a row, so several missing
    parts are all named there.
    """
    lines = [f"(part {number} of {total}) {chunk}" for number, chunk in missing]
    if len(missing) > 1:
        *head, last = [str(number) for number, _ in missing]
        lines.insert(0, f"(parts {', '.join(head)} and {last} of {total} missing)")
    return "\n".join(lines)


async def notify_long(
    text: str,
    attempts: int = 3,
    backoff: float = 2.0,
    _sleep: Callable[[float], Awaitable[None]] | None = None,
) -> tuple[int, int]:
    """Send a report of any length as consecutive messages.

    Each chunk is retried with exponential backoff. Returns
    `(chunks_sent, chunks_total)` so callers can record partial delivery
    instead of treating it as success. The alert log gets the whole report
    once; when only some chunks got through, it gets those as one delivered
    row and the missing ones as one undelivered row. Inside a private()
    block nothing is recorded.
    """
    sleep = _sleep or asyncio.sleep
    chunks = split_text(text)
    arrived: list[str] = []
    missing: list[tuple[int, str]] = []
    record = not _unrecorded.get()
    with private():
        for number, chunk in enumerate(chunks, 1):
            for attempt in range(attempts):
                if await notify(chunk):
                    arrived.append(chunk)
                    break
                if attempt < attempts - 1:
                    await sleep(backoff * (2**attempt))
            else:
                missing.append((number, chunk))
    if record and arrived and missing:
        await _record("\n".join(arrived), True)
        await _record(_missing_text(missing, len(chunks)), False)
    elif record:
        await _record(text, not missing)
    return len(arrived), len(chunks)


async def send_typing() -> bool:
    """Send 'typing' chat action so the user sees the bot is working."""
    r = await _call("sendChatAction", {"action": "typing"}, timeout=QUICK_TIMEOUT_S)
    return r is not None and r.is_success


async def send_status(text: str) -> int | None:
    """Send a status message and return its message_id for later editing/deletion."""
    r = await _call("sendMessage", {"text": text})
    if r is None or not r.is_success:
        return None
    return r.json().get("result", {}).get("message_id")


async def edit_status(message_id: int, text: str) -> bool:
    """Edit a previously sent status message."""
    if not message_id:
        return False
    r = await _call("editMessageText", {"message_id": message_id, "text": text})
    return r is not None and r.is_success


async def delete_message(message_id: int) -> bool:
    """Delete a message by ID."""
    if not message_id:
        return False
    r = await _call(
        "deleteMessage", {"message_id": message_id}, timeout=QUICK_TIMEOUT_S
    )
    return r is not None and r.is_success
