"""Tests of the loop after an error: the retry by a yield, the ending, and the state that it goes back to.

Docs: architecture/jobs/retries-and-limits.md#one-retry-mechanism
Docs: architecture/jobs/loop.md#a-job-iteration
Docs: architecture/jobs/loop.md#yields
Docs: architecture/jobs/releases.md#changing-a-saved-state
Docs: architecture/jobs/observability.md#the-end-cause
"""

import asyncio
import logging
from collections.abc import Sequence
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import RowMapping
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from typing_extensions import override

from crm_jobs import (
    UNSTORABLE_STATE,
    ImportInput,
    ImportState,
    ImportWithFailingDoneWork,
    ImportWithSteps,
    Step,
    finish,
    go_on,
    make_failing_step,
    make_step_with_result,
    swallow_cancellation,
    turn_cancellation_into_error,
)
from database_rows import (
    LARGEST_BIGINT,
    UNUSED_PROCRASTINATE_JOB_ID,
    insert_dispatched_job,
    read_procrastinate_jobs,
    read_rows_of,
)
from job_runs import (
    EACH_TIME_CHECKPOINT_SETTINGS,
    JOBS_COUNT_AFTER_FIRST_RUN,
    ONE_SECOND_TIMEOUT_SETTINGS,
    RETRY_SETTINGS,
    make_job_runner,
    run_once,
    should_stop_by_default,
)
from procrastinate_iteration._internal.loop.run_writes import RunWriter
from procrastinate_iteration._internal.storage.tables import job_records, permits, wake_ups
from procrastinate_iteration.definitions import (
    Continue,
    Finish,
    IterationResult,
    JobIteration,
    JobIterationContext,
)
from procrastinate_iteration.errors import (
    CallOutcome,
    ExternalCallError,
    PermanentError,
    RateLimitedError,
    TemporaryError,
    ThrottleScope,
)
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.submitted_jobs import DoneWork

FIRST_DELAY = timedelta(seconds=RETRY_SETTINGS.job_retry_first_delay_seconds)
"""The wait after the first error in a row, by the settings that `run_once` uses.

Each further error doubles it.
"""


class BareRateLimitedError(RateLimitedError):
    """A host app's own error whose constructor forgets the one of its base."""

    def __init__(self) -> None:
        pass


class BareTemporaryError(TemporaryError):
    """A host app's own error whose constructor forgets the one of its base."""

    def __init__(self) -> None:
        pass


class BarePermanentError(PermanentError):
    """A host app's own error whose constructor forgets the one of its base."""

    def __init__(self) -> None:
        pass


class ImportWithFailingPick(ImportWithSteps):
    @override
    def pick_iteration(self, state: ImportState, job_input: ImportInput) -> JobIteration[ImportInput, ImportState]:
        raise PermanentError(reason="not-from-a-job-iteration")


class ImportWithGivenDoneWork(ImportWithSteps):
    """Gives the done work that a test sets, which may be of any type."""

    def __init__(self, done_work: Any, *steps: Step) -> None:
        super().__init__(*steps)
        self.done_work = done_work

    @override
    def get_done_work(self, state: ImportState, job_input: ImportInput) -> DoneWork | None:
        return self.done_work


async def await_cancelled_task(
    state: ImportState, context: JobIterationContext[ImportInput]
) -> IterationResult[ImportState]:
    task = asyncio.create_task(asyncio.Event().wait())
    task.cancel()
    await task
    return Finish(state)


async def return_none(state: ImportState, context: JobIterationContext[ImportInput]) -> Any:
    return None


async def drop_unknown_fields(
    state: ImportState, context: JobIterationContext[ImportInput]
) -> IterationResult[ImportState]:
    return Continue(ImportState(next_page=state.next_page + 1))


def compute_delay(entry: RowMapping) -> timedelta:
    return entry["due_at"] - entry["entered_at"]


# ---- Main cases ----


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("error", "expected_last_error", "expected_errors_count", "expected_delay"),
    [
        # The last error is its kind and its outcome.
        pytest.param(
            TemporaryError(outcome=CallOutcome.UNKNOWN),
            ("temporary", "unknown"),
            3,
            FIRST_DELAY * 4,
            id="temporary-error",
        ),
        pytest.param(TimeoutError(), ("unexpected", None), 3, FIRST_DELAY * 4, id="own-timeout"),
        pytest.param(ExternalCallError(), ("unexpected", None), 3, FIRST_DELAY * 4, id="base-of-typed-errors"),
        pytest.param(
            BareRateLimitedError(), ("unexpected", None), 3, FIRST_DELAY * 4, id="rate-limited-without-attributes"
        ),
        pytest.param(BareTemporaryError(), ("unexpected", None), 3, FIRST_DELAY * 4, id="temporary-without-attributes"),
        pytest.param(BarePermanentError(), ("unexpected", None), 3, FIRST_DELAY * 4, id="permanent-without-attributes"),
        pytest.param(
            RateLimitedError(scope=ThrottleScope.TENANT, retry_after=timedelta(minutes=30)),
            ("rate-limited", "no-effect"),
            2,
            timedelta(minutes=30),
            id="rate-limited-with-wait",
        ),
        pytest.param(
            # The second run in a row without progress
            RateLimitedError(scope=ThrottleScope.TENANT),
            ("rate-limited", "no-effect"),
            2,
            FIRST_DELAY * 2,
            id="rate-limited-without-wait",
        ),
    ],
)
def test_error_makes_submitted_job_wait_for_next_try(
    engine: AsyncEngine,
    error: Exception,
    expected_last_error: tuple[str, str | None],
    expected_errors_count: int,
    expected_delay: timedelta,
):
    async def fail_and_read():
        run = await run_once(
            engine,
            ImportWithSteps(make_failing_step(error)),
            tenant="acme",
            temporary_errors_count=2,
            runs_without_progress_count=1,
            finished_iterations_count=4,
            saved_state={"next_page": 5},
        )
        return (
            run.record,
            run.entries,
            await read_rows_of(engine, permits),
            await read_rows_of(engine, wake_ups),
            await read_procrastinate_jobs(engine),
        )

    record, [entry], permit_rows, wake_up_rows, [wake_up_job] = asyncio.run(fail_and_read())

    assert (record["status"], record["pending_reason"]) == ("pending", "retry-time")
    assert (record["last_error_kind"], record["last_error_outcome"]) == expected_last_error
    assert record["temporary_errors_count"] == expected_errors_count
    assert record["runs_without_progress_count"] == 2
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 5}, 4)
    assert compute_delay(entry) == expected_delay
    assert permit_rows == []
    assert wake_up_rows == [{"tenant": "acme", "due_at": entry["due_at"], "procrastinate_job_id": wake_up_job["id"]}]


@pytest.mark.main_case
def test_finished_job_iteration_starts_count_of_errors_anew(engine: AsyncEngine):
    definition = ImportWithSteps(go_on, make_failing_step(TemporaryError(outcome=CallOutcome.UNKNOWN)))

    run = asyncio.run(run_once(engine, definition, temporary_errors_count=3, runs_without_progress_count=2))
    [entry] = run.entries

    assert run.record["temporary_errors_count"] == 1
    assert run.record["runs_without_progress_count"] == 0
    assert (run.record["saved_state"], run.record["finished_iterations_count"]) == ({"next_page": 2}, 1)
    assert compute_delay(entry) == FIRST_DELAY


@pytest.mark.main_case
def test_permanent_error_ends_submitted_job(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    error = PermanentError(reason="list-deleted", item_name="customers", outcome=CallOutcome.UNKNOWN)

    async def fail_and_read():
        run = await run_once(
            engine,
            ImportWithSteps(go_on, make_failing_step(error)),
            tenant="acme",
            procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN,
        )
        return run.job_id, run.record, run.entries, await read_rows_of(engine, permits)

    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        job_id, record, entries, permit_rows = asyncio.run(fail_and_read())

    assert (record["status"], record["pending_reason"]) == ("failed", None)
    assert (record["end_cause"], record["end_reason"]) == ("permanent-error", "list-deleted")
    assert (record["end_item_name"], record["end_outcome"]) == ("customers", "unknown")
    assert (record["last_error_kind"], record["last_error_outcome"]) == ("permanent", "unknown")
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 2}, 1)
    assert (entries, permit_rows) == ([], [])
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.INFO,
            (
                f"The submitted job {job_id} of `import-with-steps` for the tenant acme ended as failed after 0 calls"
                " to external services, with the end cause: permanent-error (`list-deleted`)"
            ),
        )
    ]


@pytest.mark.main_case
@pytest.mark.parametrize(
    "overrunning_step",
    [
        pytest.param(swallow_cancellation, id="swallows-cut"),
        pytest.param(turn_cancellation_into_error, id="turns-cut-into-error"),
    ],
)
def test_job_iteration_over_its_time_is_cut_and_retried(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, overrunning_step: Step
):
    run = asyncio.run(
        run_once(engine, ImportWithSteps(overrunning_step), settings=ONE_SECOND_TIMEOUT_SETTINGS, tenant="acme")
    )
    [entry] = run.entries

    assert (run.record["status"], run.record["pending_reason"]) == ("pending", "retry-time")
    assert (run.record["last_error_kind"], run.record["last_error_outcome"]) == ("overrun", None)
    assert (run.record["temporary_errors_count"], run.record["finished_iterations_count"]) == (1, 0)
    assert compute_delay(entry) == FIRST_DELAY
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.WARNING,
            (
                f"A job iteration of the submitted job {run.job_id} of `import-with-steps` for the tenant acme was cut"
                " after 1 seconds"
            ),
        )
    ]


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("definition_class", "steps", "stored_values", "expected_error_text"),
    [
        pytest.param(
            ImportWithSteps,
            [],
            {"saved_state": {"next_page": "page-token-7"}},
            "A model refuses its values, or holds one that has no form in JSON (model: `ImportState`, problems:"
            " `next_page`: int_parsing)",
            id="refused-state",
        ),
        pytest.param(
            ImportWithSteps,
            [],
            {"job_input": {"page_count": "page-token-7"}},
            "A model refuses its values, or holds one that has no form in JSON (model: `ImportInput`, problems:"
            " `page_count`: int_parsing)",
            id="refused-input",
        ),
        pytest.param(
            ImportWithFailingPick,
            [],
            {},
            "The call to the external service can never succeed (reason: not-from-a-job-iteration, outcome: no-effect)",
            id="failing-pick",
        ),
        pytest.param(
            ImportWithSteps,
            [return_none],
            {},
            "A job iteration has to return `Continue` or `Finish` (`NoneType`)",
            id="other-result",
        ),
        pytest.param(
            ImportWithSteps,
            [drop_unknown_fields],
            {"saved_state": {"next_page": 1, "cursor": "from-newer-release"}},
            "The saved state holds an unknown field that it may not hold, or lacks one that it has to keep"
            " (field: `cursor`)",
            id="dropped-unknown-field",
        ),
        pytest.param(
            ImportWithSteps,
            [make_step_with_result(Finish(ImportState(), details={"skipped": {1: "page-token-7"}}))],
            {},
            "The details of `Finish` hold something that has no form in JSON (under the key 'skipped')",
            id="details-without-json-form",
        ),
        pytest.param(
            ImportWithSteps,
            [make_step_with_result(Finish(UNSTORABLE_STATE))],
            {},
            "A model refuses its values, or holds one that has no form in JSON (model: `ImportState`, problems:"
            " `next_page`: int_parsing)",
            id="unstorable-final-state",
        ),
    ],
)
def test_problem_with_job_definition_is_unexpected_error_that_changes_no_state(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    definition_class: type[ImportWithSteps],
    steps: Sequence[Step],
    stored_values: dict[str, Any],
    expected_error_text: str,
):
    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        run = asyncio.run(
            run_once(
                engine,
                definition_class(*steps),
                procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN,
                temporary_errors_count=1,
                **stored_values,
            )
        )
    [entry] = run.entries

    assert (run.record["status"], run.record["pending_reason"]) == ("pending", "retry-time")
    assert run.record["last_error_kind"] == "unexpected"
    assert (run.record["temporary_errors_count"], run.record["runs_without_progress_count"]) == (2, 1)
    assert run.record["saved_state"] == stored_values.get("saved_state", {"next_page": 1})
    assert run.record["finished_iterations_count"] == 0
    assert compute_delay(entry) == FIRST_DELAY * 2
    [log_record] = caplog.records
    assert log_record.exc_info is not None
    assert str(log_record.exc_info[1]) == expected_error_text


@pytest.mark.main_case
def test_checkpoint_with_unstorable_state_goes_back_to_state_that_was_saved_last(engine: AsyncEngine):
    run = asyncio.run(
        run_once(
            engine,
            ImportWithSteps(make_step_with_result(Continue(UNSTORABLE_STATE))),
            settings=EACH_TIME_CHECKPOINT_SETTINGS,
            saved_state={"next_page": 5},
            finished_iterations_count=4,
            done_count=4,
            total_count=9,
        )
    )
    [entry] = run.entries

    assert (run.record["status"], run.record["last_error_kind"]) == ("pending", "unexpected")
    assert (run.record["saved_state"], run.record["finished_iterations_count"]) == ({"next_page": 5}, 4)
    assert (run.record["done_count"], run.record["total_count"]) == (4, 9)
    assert (run.record["temporary_errors_count"], run.record["runs_without_progress_count"]) == (1, 1)
    assert compute_delay(entry) == FIRST_DELAY


@pytest.mark.main_case
def test_state_that_can_never_be_stored_raises_counts_from_run_to_run(engine: AsyncEngine):
    definition = ImportWithSteps(*[make_step_with_result(Continue(UNSTORABLE_STATE))] * 3)
    # The dispatcher that runs after each yield finds the entry due.
    settings = JobSchedulerSettings(
        job_checkpoint_iterations=1,
        job_retry_first_delay_seconds=0,
        job_retry_max_delay_seconds=0,
        job_retry_max_jitter_seconds=0,
    )

    async def run_three_times():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=UNUSED_PROCRASTINATE_JOB_ID)
        job_runner = make_job_runner(engine, definition, settings=settings)
        records = []
        for _ in range(3):
            [permit] = await read_rows_of(engine, permits)
            await job_runner.run(
                job_id, procrastinate_job_id=permit["procrastinate_job_id"], should_stop=should_stop_by_default
            )
            records.extend(await read_rows_of(engine, job_records))
        return records

    records = asyncio.run(run_three_times())

    assert [(record["temporary_errors_count"], record["runs_without_progress_count"]) for record in records] == [
        (1, 1),
        (2, 2),
        (3, 3),
    ]


@pytest.mark.main_case
@pytest.mark.parametrize(
    "definition_class",
    [pytest.param(ImportWithSteps, id="database-error"), pytest.param(ImportWithFailingDoneWork, id="done-work")],
)
def test_failed_checkpoint_keeps_finished_job_iterations(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, definition_class: type[ImportWithSteps]
):
    # The database is back when the yield is written.
    monkeypatch.setattr(RunWriter, "write_checkpoint", AsyncMock(side_effect=ConnectionError("the database is away")))

    run = asyncio.run(
        run_once(
            engine,
            definition_class(go_on),
            settings=EACH_TIME_CHECKPOINT_SETTINGS,
            saved_state={"next_page": 5},
            finished_iterations_count=4,
            temporary_errors_count=3,
            runs_without_progress_count=2,
        )
    )
    [entry] = run.entries

    assert (run.record["status"], run.record["last_error_kind"]) == ("pending", "unexpected")
    assert (run.record["saved_state"], run.record["finished_iterations_count"]) == ({"next_page": 6}, 5)
    assert (run.record["temporary_errors_count"], run.record["runs_without_progress_count"]) == (1, 0)
    assert compute_delay(entry) == FIRST_DELAY


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("last_step", "name_of_write"),
    [
        pytest.param(make_failing_step(TemporaryError(outcome=CallOutcome.NO_EFFECT)), "yield", id="yield"),
        pytest.param(finish, "ending", id="ending"),
    ],
)
def test_database_error_of_last_write_is_logged_without_values_and_raised(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, last_step: Step, name_of_write: str
):
    async def run_and_read():
        with pytest.raises(DBAPIError) as error_info:
            await run_once(
                engine,
                ImportWithSteps(go_on, last_step),
                tenant="acme",
                saved_state={"next_page": 1, "cursor": "page-token-7"},
                # The database refuses the next count.
                finished_iterations_count=LARGEST_BIGINT,
            )
        return error_info.value, await read_rows_of(engine, job_records), await read_rows_of(engine, permits)

    error, [record], permit_rows = asyncio.run(run_and_read())

    # The recovery task finds the submitted job with its permit.
    assert record["status"] == "running"
    assert len(permit_rows) == 1
    [log_record] = caplog.records
    assert log_record.levelno == logging.ERROR
    assert log_record.getMessage() == (
        f"The {name_of_write} of the submitted job {record['id']} of `import-with-steps` for the tenant acme could not"
        " be written"
    )
    assert log_record.exc_info is not None
    assert log_record.exc_info[1] is error
    assert "page-token-7" not in caplog.text


# ---- Side cases ----


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("error", "expected_kind", "should_have_traceback"),
    [
        pytest.param(TemporaryError(outcome=CallOutcome.UNKNOWN), "temporary", False, id="typed-error"),
        pytest.param(RuntimeError("a bug"), "unexpected", True, id="unexpected-error"),
    ],
)
def test_retry_is_logged_with_kind_of_error(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    expected_kind: str,
    should_have_traceback: bool,
):
    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        job_id = asyncio.run(
            run_once(
                engine,
                ImportWithSteps(make_failing_step(error)),
                tenant="acme",
                procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN,
            )
        ).job_id

    [log_record] = caplog.records
    assert log_record.levelno == logging.INFO
    assert log_record.getMessage() == (
        f"The submitted job {job_id} of `import-with-steps` for the tenant acme yielded for"
        f" {FIRST_DELAY.total_seconds()} seconds after an error of the kind: {expected_kind}"
    )
    assert (log_record.exc_info is not None and log_record.exc_info[1] is error) == should_have_traceback


@pytest.mark.side_case
def test_ending_has_replacement_for_characters_that_database_refuses(engine: AsyncEngine):
    error = PermanentError(reason="list\x00deleted", item_name="customers \ud83d")

    record = asyncio.run(run_once(engine, ImportWithSteps(make_failing_step(error)))).record

    assert record["status"] == "failed"
    assert (record["end_reason"], record["end_item_name"]) == ("list\ufffddeleted", "customers \ufffd")


# The error would otherwise look like a cancellation of the run, which writes nothing.
@pytest.mark.side_case
def test_job_iteration_that_awaits_cancelled_task_has_unexpected_error(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
):
    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        run = asyncio.run(
            run_once(engine, ImportWithSteps(await_cancelled_task), procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN)
        )
    [entry] = run.entries

    assert (run.record["status"], run.record["pending_reason"]) == ("pending", "retry-time")
    assert (run.record["last_error_kind"], run.record["temporary_errors_count"]) == ("unexpected", 1)
    assert compute_delay(entry) == FIRST_DELAY
    [log_record] = caplog.records
    assert log_record.exc_info is not None
    assert isinstance(log_record.exc_info[1], asyncio.CancelledError)


@pytest.mark.side_case
def test_checkpoint_with_done_work_of_other_type_keeps_finished_job_iteration(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
):
    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        record = asyncio.run(
            run_once(
                engine,
                ImportWithGivenDoneWork("page-token-7", go_on),
                settings=EACH_TIME_CHECKPOINT_SETTINGS,
                done_count=4,
                total_count=9,
            )
        ).record

    assert (record["status"], record["last_error_kind"]) == ("pending", "unexpected")
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 2}, 1)
    assert (record["done_count"], record["total_count"]) == (4, 9)
    yield_log_record = caplog.records[-1]
    assert yield_log_record.exc_info is not None
    assert str(yield_log_record.exc_info[1]) == (
        "`get_done_work` has to return a `DoneWork` or None (it returned a `str`)"
    )


@pytest.mark.side_case
def test_done_work_at_its_bounds_is_saved(engine: AsyncEngine):
    definition = ImportWithGivenDoneWork(DoneWork(done_count=0, total_count=LARGEST_BIGINT), finish)

    record = asyncio.run(run_once(engine, definition)).record

    assert record["status"] == "succeeded"
    assert (record["done_count"], record["total_count"]) == (0, LARGEST_BIGINT)


@pytest.mark.side_case
def test_retry_with_unstorable_state_goes_back_to_state_that_was_saved_last(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
):
    definition = ImportWithSteps(
        make_step_with_result(Continue(UNSTORABLE_STATE)),
        make_failing_step(TemporaryError(outcome=CallOutcome.NO_EFFECT)),
    )

    run = asyncio.run(run_once(engine, definition, tenant="acme", saved_state={"next_page": 1}))

    assert (run.record["status"], run.record["last_error_kind"]) == ("pending", "temporary")
    assert (run.record["saved_state"], run.record["finished_iterations_count"]) == ({"next_page": 1}, 0)
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.ERROR,
            (
                f"The state of the submitted job {run.job_id} of `import-with-steps` for the tenant acme cannot be"
                " stored, so it goes on from the state that was saved last"
            ),
        )
    ]


@pytest.mark.side_case
def test_stop_with_unstorable_state_is_unexpected_error(engine: AsyncEngine):
    definition = ImportWithSteps(make_step_with_result(Continue(UNSTORABLE_STATE)))

    async def stop_and_read():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7, saved_state={"next_page": 1})
        await make_job_runner(engine, definition, settings=RETRY_SETTINGS).run(
            job_id, procrastinate_job_id=7, should_stop=lambda: True
        )
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(stop_and_read())

    assert (record["status"], record["pending_reason"]) == ("pending", "retry-time")
    assert (record["last_error_kind"], record["temporary_errors_count"]) == ("unexpected", 1)
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 1}, 0)


@pytest.mark.side_case
def test_error_of_done_work_keeps_last_value_in_yield(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    last_step = make_failing_step(TemporaryError(outcome=CallOutcome.NO_EFFECT))

    run = asyncio.run(
        run_once(engine, ImportWithFailingDoneWork(go_on, last_step), tenant="acme", done_count=4, total_count=9)
    )

    assert run.record["status"] == "pending"
    assert (run.record["done_count"], run.record["total_count"]) == (4, 9)
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.ERROR,
            (
                f"The done work of the submitted job {run.job_id} of `import-with-steps` for the tenant acme cannot be"
                " worked out"
            ),
        )
    ]
