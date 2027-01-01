"""Tests of the limits by which a run ends a submitted job, each one below the limit and at it.

Docs: architecture/jobs/retries-and-limits.md#limits-on-a-submitted-job
Docs: architecture/jobs/retries-and-limits.md#the-running-time-limit
Docs: architecture/jobs/observability.md#the-end-cause
Docs: architecture/jobs/observability.md#logs
"""

import asyncio
import logging
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from crm_jobs import (
    ImportInput,
    ImportState,
    ImportWithSteps,
    Step,
    finish,
    go_on,
    make_failing_step,
    wait_for_cancellation,
)
from database_rows import read_rows_of
from job_runs import EACH_TIME_CHECKPOINT_SETTINGS, ONE_SECOND_TIMEOUT_SETTINGS, run_once
from procrastinate_iteration._internal.loop import loop
from procrastinate_iteration._internal.storage.tables import permits
from procrastinate_iteration.definitions import IterationResult, JobIterationContext
from procrastinate_iteration.errors import CallOutcome, RateLimitedError, TemporaryError, ThrottleScope
from times import FakeClock

RATE_LIMITED_ERROR = RateLimitedError(scope=ThrottleScope.TENANT, retry_after=timedelta(minutes=30))

RUNNING_TIME_LIMIT_S = ImportWithSteps.running_time_limit_seconds

TEMPORARY_ERROR = TemporaryError(outcome=CallOutcome.UNKNOWN)

UNEXPECTED_ERROR = RuntimeError("a bug")


def make_step_that_takes(clock: FakeClock, *, duration_s: float, last_part: Step) -> Step:
    """Make a step that moves the clock before it does its last part."""

    async def take_time(state: ImportState, context: JobIterationContext[ImportInput]) -> IterationResult[ImportState]:
        clock.now_s += duration_s
        return await last_part(state, context)

    return take_time


# ---- Main cases ----


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("error", "stored_counts", "expected_counts"),
    [
        # The temporary errors in a row, and the runs in a row without progress. Both limits are 5.
        pytest.param(TEMPORARY_ERROR, (3, 0), (4, 1), id="temporary-errors"),
        pytest.param(TEMPORARY_ERROR, (0, 3), (1, 4), id="runs-without-progress"),
        # Such as after a deploy that lowered the limit
        pytest.param(RATE_LIMITED_ERROR, (5, 0), (5, 1), id="rate-limited-error-does-not-count"),
    ],
)
def test_error_below_limits_is_retried(
    engine: AsyncEngine, error: Exception, stored_counts: tuple[int, int], expected_counts: tuple[int, int]
):
    run = asyncio.run(
        run_once(
            engine,
            ImportWithSteps(make_failing_step(error)),
            temporary_errors_count=stored_counts[0],
            runs_without_progress_count=stored_counts[1],
        )
    )

    assert (run.record["status"], run.record["end_cause"], run.record["end_limit_name"]) == ("pending", None, None)
    assert (run.record["temporary_errors_count"], run.record["runs_without_progress_count"]) == expected_counts
    assert len(run.entries) == 1


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("error", "stored_counts", "expected_counts", "expected_limit_name"),
    [
        # The temporary errors in a row, and the runs in a row without progress. Both limits are 5.
        pytest.param(TEMPORARY_ERROR, (0, 4), (1, 5), "runs-without-progress", id="runs-without-progress"),
        pytest.param(RATE_LIMITED_ERROR, (0, 4), (0, 5), "runs-without-progress", id="rate-limited-runs"),
        pytest.param(TEMPORARY_ERROR, (4, 4), (5, 5), "temporary-errors", id="both"),
    ],
)
def test_error_at_limit_ends_submitted_job(
    engine: AsyncEngine,
    error: Exception,
    stored_counts: tuple[int, int],
    expected_counts: tuple[int, int],
    expected_limit_name: str,
):
    async def run_and_read():
        run = await run_once(
            engine,
            ImportWithSteps(make_failing_step(error)),
            saved_state={"next_page": 5},
            finished_iterations_count=4,
            temporary_errors_count=stored_counts[0],
            runs_without_progress_count=stored_counts[1],
        )
        return run.record, run.entries, await read_rows_of(engine, permits)

    record, entries, permit_rows = asyncio.run(run_and_read())

    assert (record["status"], record["pending_reason"]) == ("failed", None)
    assert (record["end_cause"], record["end_limit_name"]) == ("limit", expected_limit_name)
    assert (record["temporary_errors_count"], record["runs_without_progress_count"]) == expected_counts
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 5}, 4)
    assert (entries, permit_rows) == ([], [])


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("duration_s", "last_steps", "expected_ending", "expected_finished_count"),
    [
        # The job iteration begins 10 seconds before the limit. The ending is the status and the name of the limit.
        pytest.param(9, [finish], ("succeeded", None), 2, id="below-limit"),
        pytest.param(10, [], ("failed", "running-time"), 1, id="at-limit"),
    ],
)
def test_running_time_limit_is_applied_at_checkpoint(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    duration_s: int,
    last_steps: list[Step],
    expected_ending: tuple[str, str | None],
    expected_finished_count: int,
):
    clock = FakeClock()
    monkeypatch.setattr(loop, "monotonic", clock)
    definition = ImportWithSteps(make_step_that_takes(clock, duration_s=duration_s, last_part=go_on), *last_steps)

    async def run_and_read():
        run = await run_once(
            engine, definition, settings=EACH_TIME_CHECKPOINT_SETTINGS, running_time_seconds=RUNNING_TIME_LIMIT_S - 10
        )
        return run.record, run.entries, await read_rows_of(engine, permits)

    record, entries, permit_rows = asyncio.run(run_and_read())

    assert (record["status"], record["end_limit_name"]) == expected_ending
    assert record["finished_iterations_count"] == expected_finished_count
    assert record["saved_state"] == {"next_page": expected_finished_count + 1}
    assert record["running_time_seconds"] == RUNNING_TIME_LIMIT_S - 10 + duration_s
    assert (entries, permit_rows) == ([], [])


@pytest.mark.main_case
def test_last_job_iteration_ends_as_succeeded_above_running_time_limit(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
):
    clock = FakeClock()
    monkeypatch.setattr(loop, "monotonic", clock)
    definition = ImportWithSteps(make_step_that_takes(clock, duration_s=20, last_part=finish))

    record = asyncio.run(run_once(engine, definition, running_time_seconds=RUNNING_TIME_LIMIT_S - 10)).record

    assert (record["status"], record["end_cause"]) == ("succeeded", "finished")
    assert record["running_time_seconds"] == RUNNING_TIME_LIMIT_S + 10


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("last_error_kind", "expected_level", "expected_text_end"),
    [
        pytest.param(None, logging.INFO, "with the end cause: limit (running-time)", id="without-error"),
        pytest.param(
            "unexpected",
            logging.ERROR,
            "since it reached a limit after an unexpected error. The end cause: limit (running-time)",
            id="unexpected-error",
        ),
    ],
)
def test_running_time_limit_is_applied_at_begin(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    last_error_kind: str | None,
    expected_level: int,
    expected_text_end: str,
):
    definition = ImportWithSteps()

    async def run_and_read():
        run = await run_once(
            engine,
            definition,
            tenant="acme",
            running_time_seconds=RUNNING_TIME_LIMIT_S,
            saved_state={"next_page": 5},
            procrastinate_jobs_count=3,
            last_error_kind=last_error_kind,
        )
        return run.job_id, run.record, run.entries, await read_rows_of(engine, permits)

    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        job_id, record, entries, permit_rows = asyncio.run(run_and_read())

    assert definition.received_states == []
    assert (record["status"], record["pending_reason"]) == ("failed", None)
    assert (record["end_cause"], record["end_limit_name"]) == ("limit", "running-time")
    assert record["last_error_kind"] == last_error_kind
    assert record["saved_state"] == {"next_page": 5}
    assert record["procrastinate_jobs_count"] == 4
    assert (entries, permit_rows) == ([], [])
    [log_record] = caplog.records
    assert log_record.levelno == expected_level
    assert log_record.getMessage() == (
        f"The submitted job {job_id} of `import-with-steps` for the tenant acme ended as failed after 0 calls to"
        f" external services, {expected_text_end}"
    )
    # Another run met the error.
    assert log_record.exc_info is None


# ---- Side cases ----


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("step", "expected_level", "expected_kind", "expected_exception", "expected_text_end"),
    [
        pytest.param(
            make_failing_step(TEMPORARY_ERROR),
            logging.INFO,
            "temporary",
            None,
            "with the end cause: limit (temporary-errors)",
            id="temporary-error",
        ),
        pytest.param(
            make_failing_step(UNEXPECTED_ERROR),
            logging.ERROR,
            "unexpected",
            UNEXPECTED_ERROR,
            "since it reached a limit after an unexpected error. The end cause: limit (temporary-errors)",
            id="unexpected-error",
        ),
        pytest.param(
            wait_for_cancellation,
            logging.ERROR,
            "overrun",
            None,
            "since it reached a limit after an overrun. The end cause: limit (temporary-errors)",
            id="overrun",
        ),
    ],
)
def test_ending_at_limit_is_logged_as_error_when_last_error_points_at_host_app(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    step: Step,
    expected_level: int,
    expected_kind: str,
    expected_exception: Exception | None,
    expected_text_end: str,
):
    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        run = asyncio.run(
            run_once(
                engine,
                ImportWithSteps(step),
                settings=ONE_SECOND_TIMEOUT_SETTINGS,
                tenant="acme",
                temporary_errors_count=4,
            )
        )

    assert (run.record["status"], run.record["last_error_kind"]) == ("failed", expected_kind)
    log_record = caplog.records[-1]
    assert log_record.levelno == expected_level
    assert log_record.getMessage() == (
        f"The submitted job {run.job_id} of `import-with-steps` for the tenant acme ended as failed after 0 calls to"
        f" external services, {expected_text_end}"
    )
    assert (log_record.exc_info[1] if log_record.exc_info else None) is expected_exception


# The end cause would otherwise hide that this release cannot read the state.
@pytest.mark.side_case
def test_state_of_other_version_comes_before_running_time_limit(engine: AsyncEngine):
    record = asyncio.run(
        run_once(engine, ImportWithSteps(), state_version=2, running_time_seconds=RUNNING_TIME_LIMIT_S)
    ).record

    assert (record["end_cause"], record["end_limit_name"]) == ("saved-state-version", None)
