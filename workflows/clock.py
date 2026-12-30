"""Timestamp helpers: what the stores write, and what messages show."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo


def utcnow() -> datetime:
    return datetime.now(UTC)


def utcnow_iso() -> str:
    """Current UTC time as ISO 8601 with offset, the format every store
    writes to its created_at / updated_at columns."""
    return utcnow().isoformat()


def local_time(when: datetime, tz_name: str) -> str:
    """``6:05 PM`` in the given timezone."""
    return when.astimezone(ZoneInfo(tz_name)).strftime("%I:%M %p").lstrip("0")


def local_label(when: datetime, tz_name: str) -> str:
    """``Sat Dec 26, 6:05 PM`` in the given timezone, for Telegram text."""
    day = when.astimezone(ZoneInfo(tz_name))
    return f"{day:%a %b} {day.day}, {local_time(when, tz_name)}"
