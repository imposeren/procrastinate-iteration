"""Tests of the delays before the next try.

Docs: architecture/jobs/retries-and-limits.md#one-retry-mechanism
"""

import random
from datetime import timedelta

import pytest

from procrastinate_iteration._internal.retries import RetryDelays
from procrastinate_iteration.errors import RateLimitedError, ThrottleScope
from procrastinate_iteration.settings import JobSchedulerSettings

LONGEST_GIVEN_WAIT_S = 365 * 86400
"""The longest wait of a rate limited error that counts."""


def make_settings(*, growth: int = 3, max_jitter_seconds: int = 0) -> JobSchedulerSettings:
    """Make settings with a first delay of 2 and a longest one of 50 seconds."""
    return JobSchedulerSettings(
        job_retry_first_delay_seconds=2,
        job_retry_delay_growth=growth,
        job_retry_max_delay_seconds=50,
        job_retry_max_jitter_seconds=max_jitter_seconds,
    )


@pytest.fixture
def largest_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let every random jitter be the largest one that the settings allow."""

    def pick_upper_bound(lower_bound: float, upper_bound: float) -> float:
        return upper_bound

    monkeypatch.setattr(random, "uniform", pick_upper_bound)


# ---- Main cases ----


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("failures_in_a_row_count", "expected_seconds"),
    [
        pytest.param(1, 2, id="first"),
        pytest.param(3, 18, id="last-below-maximum"),
        pytest.param(4, 50, id="first-above-maximum"),
        pytest.param(10**9, 50, id="huge-count"),
    ],
)
def test_retry_delay_grows_up_to_maximum(failures_in_a_row_count: int, expected_seconds: int):
    delay = RetryDelays(make_settings(growth=3)).compute_retry_delay(failures_in_a_row_count=failures_in_a_row_count)

    assert delay == timedelta(seconds=expected_seconds)


@pytest.mark.main_case
@pytest.mark.usefixtures("largest_jitter")
@pytest.mark.parametrize(
    ("retry_after", "expected_seconds"),
    [
        pytest.param(timedelta(minutes=10), 605, id="above-longest-delay"),
        pytest.param(timedelta(seconds=-1), 5, id="in-past"),
        pytest.param(timedelta(days=365, seconds=1), LONGEST_GIVEN_WAIT_S + 5, id="just-too-far"),
    ],
)
def test_rate_limited_delay_is_wait_of_error_with_jitter(retry_after: timedelta, expected_seconds: int):
    delay = RetryDelays(make_settings(max_jitter_seconds=5)).compute_rate_limited_delay(
        RateLimitedError(scope=ThrottleScope.SERVICE, retry_after=retry_after),
        runs_without_progress_count=3,
    )

    assert delay == timedelta(seconds=expected_seconds)


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("runs_without_progress_count", "expected_seconds"),
    [
        pytest.param(0, 2, id="with-progress"),
        pytest.param(3, 18, id="third-without-progress"),
    ],
)
def test_rate_limited_delay_without_given_wait_grows_with_runs_without_progress(
    runs_without_progress_count: int, expected_seconds: int
):
    delay = RetryDelays(make_settings(growth=3)).compute_rate_limited_delay(
        RateLimitedError(scope=ThrottleScope.SERVICE),
        runs_without_progress_count=runs_without_progress_count,
    )

    assert delay == timedelta(seconds=expected_seconds)


# ---- Side cases ----


@pytest.mark.side_case
def test_retry_delay_without_growth_stays_first_one():
    delay = RetryDelays(make_settings(growth=1)).compute_retry_delay(failures_in_a_row_count=100)

    assert delay == timedelta(seconds=2)


# Submitted jobs that failed together would otherwise all come back at the same moment.
@pytest.mark.side_case
@pytest.mark.usefixtures("largest_jitter")
def test_jitter_comes_on_top_of_longest_delay():
    delay = RetryDelays(make_settings(max_jitter_seconds=5)).compute_retry_delay(failures_in_a_row_count=100)

    assert delay == timedelta(seconds=55)
