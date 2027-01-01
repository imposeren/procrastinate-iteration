"""The time in tests: a clock that a test moves, and times that do not come during a test run."""

from datetime import UTC, datetime, timedelta

RETRY_AT = datetime.now(UTC) + timedelta(days=30)
"""A retry time that stays in the future during a test run, and is not too far away to be taken as it is."""

POLL_INTERVAL_S = 0.01
"""How long a test sleeps before it looks again for something that nothing tells it about."""

WAIT_TIMEOUT_S = 30
"""Only ends a test that would hang."""


class FakeClock:
    """A worker's clock that only moves when a test moves it."""

    def __init__(self) -> None:
        self.now_s = 1000.0

    def __call__(self) -> float:
        return self.now_s
