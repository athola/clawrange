"""Single-use confirmation codes with per-proposal attempts and a send limit.

Pure: no network and no clock reads (``now`` is injected). A code is only
redeemable by someone who read it where it was sent (Telegram), so the store
guards two things: guessing, and a caller that floods the owner with codes.

- A wrong code counts against every proposal pending at that moment; a
  proposal that has taken ``attempts`` wrong codes is dropped. A wrong code
  while nothing is pending counts against nothing, so a caller with no
  proposal cannot lock the owner out (unlike a global lockout).
  Guessing stays bounded: ``max_pending`` proposals x ``attempts`` guesses
  against a million codes.
- A code issued a short while ago is no guess: sent again or late, it is
  refused without counting against the others.
- Issuing is limited: one code per ``min_interval`` and ``per_hour`` codes
  per rolling hour. A refused issue raises ``Throttled`` and stores nothing.

Codes live in memory: a restart forgets every pending code.
"""

from __future__ import annotations

import secrets
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

ISSUED_MEMORY = timedelta(minutes=10)
ISSUED_CAP = 50


class Throttled(Exception):
    """Too many codes asked for; the message says how long to wait."""


class InvalidCode(Exception):
    """The code is wrong, used or expired; the message is safe to show."""


class Cancelled(InvalidCode):
    """A wrong code used up the last attempt of one or more pending codes."""

    def __init__(self, dropped: int, attempts: int) -> None:
        self.dropped = dropped
        self.attempts = attempts
        super().__init__(
            f"Invalid code: {self.sentence('request')}; ask again for a new code."
        )

    def sentence(self, noun: str) -> str:
        """What happened, for the owner. A wrong code counts against every
        pending code, so one guess can cancel several at once."""
        took = f"took {self.attempts} wrong codes and"
        if self.dropped == 1:
            return f"a pending {noun} {took} was cancelled"
        return f"{self.dropped} pending {noun}s {took} were cancelled"


@dataclass
class _Entry:
    payload: Any
    expires: datetime
    misses: int = 0


class ConfirmationCodes:
    def __init__(
        self,
        *,
        ttl: timedelta,
        max_pending: int = 5,
        attempts: int = 3,
        min_interval: timedelta = timedelta(seconds=30),
        per_hour: int = 5,
    ) -> None:
        self.ttl = ttl
        self.max_pending = max_pending
        self.attempts = attempts
        self.min_interval = min_interval
        self.per_hour = per_hour
        self._pending: OrderedDict[str, _Entry] = OrderedDict()
        self._issued_at: list[datetime] = []
        self._known: dict[str, datetime] = {}
        self.evicted = 0

    def __len__(self) -> int:
        return len(self._pending)

    def _purge(self, now: datetime) -> None:
        for code in [c for c, e in self._pending.items() if e.expires < now]:
            del self._pending[code]

    def check_rate(self, now: datetime) -> None:
        """Raise Throttled when another code may not be sent yet."""
        # min(): after the clock steps back, a code from "later" counts as sent
        # now, or the wait would last as long as the step.
        self._issued_at = [
            min(t, now) for t in self._issued_at if now - t < timedelta(hours=1)
        ]
        if self._issued_at and now - self._issued_at[-1] < self.min_interval:
            wait = self.min_interval - (now - self._issued_at[-1])
            raise Throttled(
                f"A code was just sent; wait {int(wait.total_seconds()) + 1} "
                "seconds before asking for another."
            )
        if len(self._issued_at) >= self.per_hour:
            raise Throttled(
                f"{self.per_hour} codes were sent in the last hour; "
                "wait before asking for another."
            )

    def issue(self, payload: Any, now: datetime) -> str:
        """Store ``payload`` under a new code. Raises Throttled.

        Past ``max_pending`` the oldest code is dropped; ``evicted`` counts
        those so the shell can log it.
        """
        self.check_rate(now)
        self._purge(now)
        code = f"{secrets.randbelow(1_000_000):06d}"
        while code in self._pending:
            code = f"{secrets.randbelow(1_000_000):06d}"
        self._pending[code] = _Entry(payload, now + self.ttl)
        self._issued_at.append(now)
        self._remember(code, now)
        while len(self._pending) > self.max_pending:
            self._pending.popitem(last=False)
            self.evicted += 1
        return code

    def live(self, code: Any, now: datetime) -> bool:
        """Whether ``code`` is pending and unexpired; counts no attempt."""
        self._purge(now)
        return isinstance(code, str) and code in self._pending

    def _remember(self, code: str, now: datetime) -> None:
        for old in [c for c, t in self._known.items() if now - t > ISSUED_MEMORY]:
            del self._known[old]
        self._known[code] = now
        while len(self._known) > ISSUED_CAP:
            self._known.pop(next(iter(self._known)))

    def discard(self, code: str) -> None:
        """Forget a code that could not be delivered (it still counts as sent)."""
        self._pending.pop(code, None)
        self._known.pop(code, None)

    def redeem(self, code: Any, now: datetime) -> Any:
        """The payload for a live code, once. Raises InvalidCode."""
        self._purge(now)
        entry = self._pending.pop(code, None) if isinstance(code, str) else None
        if entry is not None:
            return entry.payload
        issued = self._known.get(code) if isinstance(code, str) else None
        if issued is not None and now - issued <= ISSUED_MEMORY:
            raise InvalidCode("That code was already used or has expired.")
        if not self._pending:
            raise InvalidCode("Invalid or expired code.")
        dropped = 0
        for key in list(self._pending):
            self._pending[key].misses += 1
            if self._pending[key].misses >= self.attempts:
                del self._pending[key]
                dropped += 1
        if dropped:
            raise Cancelled(dropped, self.attempts)
        raise InvalidCode("Invalid or expired code.")
