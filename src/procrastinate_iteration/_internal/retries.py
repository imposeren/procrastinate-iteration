"""The delays before a submitted job is tried again.

Docs: architecture/jobs/retries-and-limits.md#one-retry-mechanism
"""

import random
from datetime import timedelta

from procrastinate_iteration.errors import RateLimitedError
from procrastinate_iteration.settings import JobSchedulerSettings

LONGEST_GIVEN_WAIT = timedelta(days=365)
"""The longest wait that an external service or a usage guard can ask for.

A longer one counts as this one. This wait is far below what a `timedelta` and a time of PostgreSQL can hold, so a
sum with it never overflows.
"""


class RetryDelays:
    """The waits before a next try, with the settings of one job scheduler."""

    def __init__(self, settings: JobSchedulerSettings) -> None:
        """Take the settings.

        Args:
            settings: The first delay, its growth, its maximum and the largest jitter.
        """
        self.settings = settings

    def compute_retry_delay(self, *, failures_in_a_row_count: int) -> timedelta:
        """Work out the wait after a temporary or an unexpected error.

        Args:
            failures_in_a_row_count: How many such errors came in a row, this one included. At least 1.

        Returns:
            The delay, with a random jitter.
        """
        max_delay_seconds = self.settings.job_retry_max_delay_seconds
        # A growth of 2 or more is above the maximum after this many steps, so a larger power is never worked out.
        exponent = min(failures_in_a_row_count - 1, max_delay_seconds.bit_length())
        grown_delay_seconds = (
            self.settings.job_retry_first_delay_seconds * self.settings.job_retry_delay_growth**exponent
        )
        return timedelta(seconds=min(grown_delay_seconds, max_delay_seconds)) + self.pick_jitter()

    def compute_rate_limited_delay(self, error: RateLimitedError, *, runs_without_progress_count: int) -> timedelta:
        """Work out the wait after a rate-limited error.

        Args:
            error: The error, with the wait that the external service gave, if any.
            runs_without_progress_count: The Procrastinate jobs in a row without progress, this one included. 0 when
                this one made progress, which gives the first delay.

        Returns:
            The wait that the error gives, at most `LONGEST_GIVEN_WAIT`, or without one a delay that grows with the
            count. A random jitter comes on top.
        """
        if error.retry_after is None:
            return self.compute_retry_delay(failures_in_a_row_count=max(runs_without_progress_count, 1))
        return min(max(error.retry_after, timedelta()), LONGEST_GIVEN_WAIT) + self.pick_jitter()

    def pick_jitter(self) -> timedelta:
        """Pick the random time that keeps submitted jobs with one wait from coming back at the same moment."""
        return timedelta(seconds=random.uniform(0, self.settings.job_retry_max_jitter_seconds))
