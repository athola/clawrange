"""The test clock never runs backwards (conftest, helpers.ticking)."""

from datetime import UTC, datetime, timedelta

import clock
from tests.helpers import ticking

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def test_ticking_moves_forward_when_the_real_clock_does_not():
    readings = iter([T0, T0, T0 - timedelta(seconds=5), T0 + timedelta(seconds=1)])
    now = ticking(lambda: next(readings))
    seen = [now() for _ in range(4)]
    assert seen == sorted(set(seen))
    assert seen[-1] == T0 + timedelta(seconds=1)


def test_every_test_runs_on_the_ticking_clock():
    stamps = [clock.utcnow_iso() for _ in range(2000)]
    assert stamps == sorted(set(stamps))
