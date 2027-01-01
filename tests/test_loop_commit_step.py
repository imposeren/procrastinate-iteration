"""Tests of the commit step: its writes commit with the state or the ending, and its errors undo both.

Docs: architecture/jobs/loop.md#the-commit-step
Docs: architecture/jobs/observability.md#progress
Docs: architecture/setup.md#sessions-and-transactions
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from crm_jobs import (
    UNSTORABLE_STATE,
    ImportInput,
    ImportState,
    ImportWithFailingDoneWork,
    ImportWithSteps,
    Step,
    finish,
    go_on,
    make_step_with_result,
)
from database_rows import LARGEST_BIGINT, read_rows_of
from host_code import (
    await_cancelled_task,
    break_deferred_constraint,
    commit_with_statement,
    ignore_database_error,
    read_host_app_texts,
    run_failing_statement,
    swallow_cancellation_in_host_code,
    wait_for_cancellation_in_host_code,
    write_host_app_row,
)
from job_runs import (
    JOBS_COUNT_AFTER_FIRST_RUN,
    ONE_SECOND_TIMEOUT_SETTINGS,
    RETRY_SETTINGS,
    RUN_ONCE_PROCRASTINATE_JOB_ID,
    run_once,
)
from procrastinate_iteration._internal.loop import loop
from procrastinate_iteration._internal.loop.run_writes import RunWriter
from procrastinate_iteration._internal.storage.tables import job_records, permits
from procrastinate_iteration.definitions import (
    CommitStep,
    Continue,
    Finish,
    IterationResult,
    JobIterationContext,
)
from procrastinate_iteration.errors import (
    CallOutcome,
    PermanentError,
    TemporaryError,
)
from times import WAIT_TIMEOUT_S, FakeClock

IN_CHECKPOINT_AND_ENDING = pytest.mark.parametrize(
    "result_class", [pytest.param(Continue, id="checkpoint"), pytest.param(Finish, id="ending")]
)
"""The class of the result with the commit step.

Without an error, a `Continue` needs one more job iteration.
"""

STEP_ROW_TEXT = "from step"
"""The text of the row that `write_row` writes in a commit step."""


def make_iteration_with_commit_step(
    result_class: type[Continue[Any]] | type[Finish[Any]], commit_step: CommitStep
) -> Step:
    """Make a job iteration that goes one page on and returns the commit step."""

    async def return_commit_step(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        next_state = state.model_copy(update={"next_page": state.next_page + 1})
        return result_class(next_state, commit_step=commit_step)

    return return_commit_step


async def write_row(session: AsyncSession) -> None:
    await write_host_app_row(session, STEP_ROW_TEXT)


def make_commit_step(last_part: Callable[[AsyncSession], Awaitable[object]]) -> CommitStep:
    """Make a commit step that writes a row before its last part."""

    async def write_row_first(session: AsyncSession) -> None:
        await write_row(session)
        await last_part(session)

    return write_row_first


def make_failing_commit_step(error: Exception) -> CommitStep:
    async def fail(session: AsyncSession) -> None:
        raise error

    return make_commit_step(fail)


async def turn_cancellation_into_error_in_host_code(session: AsyncSession) -> None:
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise PermanentError(reason="list-deleted") from None


# ---- Main cases ----


@pytest.mark.main_case
def test_step_commits_at_once_with_state(engine: AsyncEngine):
    async def write_what_commit_step_sees(session: AsyncSession) -> None:
        saved_state = await session.scalar(select(job_records.c.saved_state))
        await write_host_app_row(session, f"step sees {saved_state}")

    # The saved state and the texts of the host app's rows
    committed_values_seen_by_others = []

    async def read_and_finish(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        [record] = await read_rows_of(engine, job_records)
        committed_values_seen_by_others.append((record["saved_state"], await read_host_app_texts(engine)))
        return await finish(state, context)

    definition = ImportWithSteps(
        make_iteration_with_commit_step(Continue, write_what_commit_step_sees), read_and_finish
    )

    # The settings ask for a checkpoint after ten job iterations.
    record = asyncio.run(run_once(engine, definition)).record

    assert record["status"] == "succeeded"
    assert committed_values_seen_by_others == [({"next_page": 2}, ["step sees {'next_page': 1}"])]


@pytest.mark.main_case
def test_step_of_last_job_iteration_commits_with_ending(engine: AsyncEngine):
    async def run_and_read():
        record = (await run_once(engine, ImportWithSteps(make_iteration_with_commit_step(Finish, write_row)))).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["end_cause"]) == ("succeeded", "finished")
    assert record["saved_state"] == {"next_page": 2}
    assert host_app_texts == [STEP_ROW_TEXT]


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("result_class", "commit_step", "expected_last_error"),
    [
        # The kind and the outcome of the last error
        pytest.param(
            Continue,
            make_failing_commit_step(TemporaryError(outcome=CallOutcome.UNKNOWN)),
            ("temporary", "unknown"),
            id="temporary-error-checkpoint",
        ),
        pytest.param(
            Finish,
            make_failing_commit_step(TemporaryError(outcome=CallOutcome.UNKNOWN)),
            ("temporary", "unknown"),
            id="temporary-error-ending",
        ),
        pytest.param(
            Continue, make_commit_step(run_failing_statement), ("unexpected", None), id="database-error-checkpoint"
        ),
        pytest.param(Finish, make_commit_step(run_failing_statement), ("unexpected", None), id="database-error-ending"),
        pytest.param(
            Continue,
            make_commit_step(ignore_database_error),
            ("unexpected", None),
            id="ignored-database-error-checkpoint",
        ),
        pytest.param(
            Continue, make_commit_step(await_cancelled_task), ("unexpected", None), id="cancelled-task-checkpoint"
        ),
    ],
)
def test_error_of_step_makes_its_job_iteration_run_again(
    engine: AsyncEngine,
    result_class: type[Continue[Any]] | type[Finish[Any]],
    commit_step: CommitStep,
    expected_last_error: tuple[str, str | None],
):
    async def run_and_read():
        run = await run_once(
            engine,
            ImportWithSteps(make_iteration_with_commit_step(result_class, commit_step)),
            settings=RETRY_SETTINGS,
            saved_state={"next_page": 5},
            finished_iterations_count=4,
            temporary_errors_count=2,
        )
        return run.record, run.entries, await read_host_app_texts(engine)

    record, [entry], host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["pending_reason"]) == ("pending", "retry-time")
    assert (record["last_error_kind"], record["last_error_outcome"]) == expected_last_error
    assert (record["temporary_errors_count"], record["runs_without_progress_count"]) == (3, 1)
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 5}, 4)
    # The third error in a row, so the first delay has doubled twice.
    assert entry["due_at"] - entry["entered_at"] == timedelta(seconds=RETRY_SETTINGS.job_retry_first_delay_seconds * 4)
    assert host_app_texts == []


@pytest.mark.main_case
@IN_CHECKPOINT_AND_ENDING
def test_failed_step_keeps_job_iterations_before_it(
    engine: AsyncEngine, result_class: type[Continue[Any]] | type[Finish[Any]]
):
    failing_iteration = make_iteration_with_commit_step(result_class, make_failing_commit_step(RuntimeError("a bug")))

    record = asyncio.run(run_once(engine, ImportWithSteps(go_on, failing_iteration), temporary_errors_count=3)).record

    assert record["status"] == "pending"
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 2}, 1)
    assert (record["temporary_errors_count"], record["runs_without_progress_count"]) == (1, 0)


@pytest.mark.main_case
@IN_CHECKPOINT_AND_ENDING
def test_permanent_error_of_step_ends_submitted_job(
    engine: AsyncEngine, result_class: type[Continue[Any]] | type[Finish[Any]]
):
    commit_step = make_failing_commit_step(PermanentError(reason="list-deleted"))

    async def run_and_read():
        run = await run_once(
            engine,
            ImportWithSteps(make_iteration_with_commit_step(result_class, commit_step)),
            saved_state={"next_page": 1},
        )
        return run.record, run.entries, await read_host_app_texts(engine)

    record, entries, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["end_cause"], record["end_reason"]) == (
        "failed",
        "permanent-error",
        "list-deleted",
    )
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 1}, 0)
    assert (entries, host_app_texts) == ([], [])


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("result_class", "hanging_part"),
    [
        pytest.param(Continue, swallow_cancellation_in_host_code, id="swallows-cut-checkpoint"),
        pytest.param(Continue, turn_cancellation_into_error_in_host_code, id="turns-cut-into-error-checkpoint"),
        pytest.param(Finish, turn_cancellation_into_error_in_host_code, id="turns-cut-into-error-ending"),
    ],
)
def test_step_over_its_time_is_cut_and_its_job_iteration_runs_again(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    result_class: type[Continue[Any]] | type[Finish[Any]],
    hanging_part: Callable[[AsyncSession], Awaitable[object]],
):
    definition = ImportWithSteps(make_iteration_with_commit_step(result_class, make_commit_step(hanging_part)))

    async def run_and_read():
        run = await run_once(
            engine,
            definition,
            settings=ONE_SECOND_TIMEOUT_SETTINGS,
            tenant="acme",
            temporary_errors_count=2,
            saved_state={"next_page": 1},
        )
        return run.job_id, run.record, await read_host_app_texts(engine)

    job_id, record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["pending_reason"]) == ("pending", "retry-time")
    assert (record["last_error_kind"], record["temporary_errors_count"]) == ("overrun", 3)
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 1}, 0)
    assert host_app_texts == []
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.WARNING,
            (
                f"A commit step of the submitted job {job_id} of `import-with-steps` for the tenant acme was cut after"
                " 1 seconds"
            ),
        )
    ]


@pytest.mark.main_case
@IN_CHECKPOINT_AND_ENDING
def test_database_error_of_write_with_step_makes_job_iteration_run_again(
    engine: AsyncEngine, result_class: type[Continue[Any]] | type[Finish[Any]]
):
    async def run_and_read():
        record = (
            await run_once(
                engine,
                ImportWithSteps(make_iteration_with_commit_step(result_class, write_row)),
                # The database refuses the next count.
                finished_iterations_count=LARGEST_BIGINT,
                saved_state={"next_page": 1},
            )
        ).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["last_error_kind"]) == ("pending", "unexpected")
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 1}, LARGEST_BIGINT)
    assert host_app_texts == []


@pytest.mark.main_case
@IN_CHECKPOINT_AND_ENDING
@pytest.mark.parametrize(
    "end_transaction",
    [pytest.param(AsyncSession.commit, id="session"), pytest.param(commit_with_statement, id="statement")],
)
def test_step_that_ends_its_transaction_fails_and_nothing_else_is_saved(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    result_class: type[Continue[Any]] | type[Finish[Any]],
    end_transaction: Callable[[AsyncSession], Awaitable[object]],
):
    async def run_and_read():
        run = await run_once(
            engine,
            ImportWithSteps(make_iteration_with_commit_step(result_class, make_commit_step(end_transaction))),
            saved_state={"next_page": 1},
        )
        return run.record, run.entries, await read_host_app_texts(engine)

    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        record, entries, host_app_texts = asyncio.run(run_and_read())

    # The yield still finds the permit, also after a step that committed.
    assert (record["status"], record["last_error_kind"], len(entries)) == ("pending", "unexpected", 1)
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 1}, 0)
    assert host_app_texts == [STEP_ROW_TEXT]
    exc_info = caplog.records[-1].exc_info
    assert exc_info is not None
    assert str(exc_info[1]) == "The host app's code ended the transaction of the session that it got"


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("result_class", "name_of_write", "expected_pages"),
    [
        pytest.param(Continue, "write_checkpoint", [1, 2], id="checkpoint"),
        pytest.param(Finish, "write_ending", [1], id="ending"),
    ],
)
def test_run_goes_on_after_commit_whose_result_was_lost(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    result_class: type[Continue[Any]] | type[Finish[Any]],
    name_of_write: str,
    expected_pages: list[int],
):
    original_write = getattr(RunWriter, name_of_write)

    async def commit_and_lose_connection(*args: Any, **kwargs: Any) -> None:
        # The connection is back for the writes after this one.
        monkeypatch.setattr(RunWriter, name_of_write, original_write)
        await original_write(*args, **kwargs)
        raise ConnectionError("the connection broke during the commit")

    monkeypatch.setattr(RunWriter, name_of_write, commit_and_lose_connection)
    definition = ImportWithSteps(make_iteration_with_commit_step(result_class, write_row), finish)

    async def run_and_read():
        run = await run_once(engine, definition, tenant="acme")
        return run.job_id, run.record, await read_host_app_texts(engine)

    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        job_id, record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["last_error_kind"]) == ("succeeded", None)
    assert [state.next_page for state in definition.received_states] == expected_pages
    assert host_app_texts == [STEP_ROW_TEXT]
    job_description = f"The submitted job {job_id} of `import-with-steps` for the tenant acme"
    [start_log_record, warning_log_record, end_log_record] = caplog.records
    assert start_log_record.getMessage() == f"{job_description} started"
    assert (warning_log_record.levelno, warning_log_record.getMessage()) == (
        logging.WARNING,
        f"{job_description} goes on after an error in a write with a commit step, since the write was committed",
    )
    assert warning_log_record.exc_info is not None
    assert isinstance(warning_log_record.exc_info[1], ConnectionError)
    assert end_log_record.getMessage() == (
        f"{job_description} ended as succeeded after 0 calls to external services, with the end cause: finished"
    )


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("result_class", "name_of_write", "name_of_check"),
    [
        pytest.param(Continue, "write_checkpoint", "has_saved_checkpoint", id="checkpoint"),
        pytest.param(Finish, "write_ending", "has_saved_ending", id="ending"),
    ],
)
def test_nothing_is_written_when_result_of_commit_cannot_be_read(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    result_class: type[Continue[Any]] | type[Finish[Any]],
    name_of_write: str,
    name_of_check: str,
):
    error_of_read = ConnectionError("the database is away")
    monkeypatch.setattr(RunWriter, name_of_write, AsyncMock(side_effect=ConnectionError("the connection broke")))
    monkeypatch.setattr(RunWriter, name_of_check, AsyncMock(side_effect=error_of_read))

    async def run_and_read():
        with pytest.raises(ConnectionError) as error_info:
            await run_once(
                engine,
                ImportWithSteps(make_iteration_with_commit_step(result_class, write_row)),
                tenant="acme",
                saved_state={"next_page": 1},
            )
        return error_info.value, await read_rows_of(engine, job_records), await read_rows_of(engine, permits)

    error, [record], permit_rows = asyncio.run(run_and_read())

    assert error is error_of_read
    assert (record["status"], record["saved_state"], len(permit_rows)) == ("running", {"next_page": 1}, 1)
    [error_log_record] = caplog.records
    assert (error_log_record.levelno, error_log_record.getMessage()) == (
        logging.ERROR,
        (
            f"The submitted job {record['id']} of `import-with-steps` for the tenant acme stops, since it could not be"
            " read whether a write with a commit step was committed"
        ),
    )
    assert error_log_record.exc_info is not None
    assert error_log_record.exc_info[1] is error_of_read


@pytest.mark.main_case
def test_error_of_done_work_at_checkpoint_undoes_step(engine: AsyncEngine):
    async def run_and_read():
        record = (
            await run_once(
                engine,
                ImportWithFailingDoneWork(make_iteration_with_commit_step(Continue, write_row)),
                temporary_errors_count=2,
                saved_state={"next_page": 1},
            )
        ).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["last_error_kind"]) == ("pending", "unexpected")
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 1}, 0)
    assert record["temporary_errors_count"] == 3
    assert host_app_texts == []


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("definition_class", "commit_step", "expected_ending", "expected_texts"),
    [
        # The status, the name of the limit and the count of finished job iterations
        pytest.param(ImportWithSteps, write_row, ("failed", "running-time", 1), [STEP_ROW_TEXT], id="step"),
        pytest.param(
            ImportWithFailingDoneWork, write_row, ("failed", "running-time", 1), [STEP_ROW_TEXT], id="failing-done-work"
        ),
        pytest.param(
            ImportWithSteps,
            make_failing_commit_step(RuntimeError("a bug")),
            ("pending", None, 0),
            [],
            id="failing-step",
        ),
    ],
)
def test_step_runs_in_ending_at_running_time_limit(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    definition_class: type[ImportWithSteps],
    commit_step: CommitStep,
    expected_ending: tuple[str, str | None, int],
    expected_texts: list[str],
):
    clock = FakeClock()
    monkeypatch.setattr(loop, "monotonic", clock)

    async def reach_limit(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        clock.now_s += 10
        return await make_iteration_with_commit_step(Continue, commit_step)(state, context)

    async def run_and_read():
        # The limit is 300 seconds.
        record = (await run_once(engine, definition_class(reach_limit), running_time_seconds=290)).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["end_limit_name"], record["finished_iterations_count"]) == expected_ending
    assert record["running_time_seconds"] == 300
    assert host_app_texts == expected_texts


@pytest.mark.main_case
@IN_CHECKPOINT_AND_ENDING
def test_step_of_stale_worker_does_not_run(engine: AsyncEngine, result_class: type[Continue[Any]] | type[Finish[Any]]):
    async def lose_permit(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        async with engine.begin() as connection:
            await connection.execute(delete(permits))
        return await make_iteration_with_commit_step(result_class, write_row)(state, context)

    async def run_and_read():
        record = (await run_once(engine, ImportWithSteps(lose_permit), saved_state={"next_page": 1})).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["saved_state"]) == ("running", {"next_page": 1})
    assert host_app_texts == []


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("result_class", "waiting_part"),
    [
        pytest.param(Continue, wait_for_cancellation_in_host_code, id="lets-it-through-checkpoint"),
        pytest.param(Finish, wait_for_cancellation_in_host_code, id="lets-it-through-ending"),
        pytest.param(Continue, swallow_cancellation_in_host_code, id="swallows-it-checkpoint"),
    ],
)
def test_cancellation_from_outside_during_step_writes_nothing(
    engine: AsyncEngine,
    result_class: type[Continue[Any]] | type[Finish[Any]],
    waiting_part: Callable[[AsyncSession], Awaitable[object]],
):
    async def cancel_during_step():
        commit_step_started = asyncio.Event()

        async def start_waiting(session: AsyncSession) -> None:
            commit_step_started.set()
            await waiting_part(session)

        definition = ImportWithSteps(make_iteration_with_commit_step(result_class, make_commit_step(start_waiting)))
        run_task = asyncio.create_task(run_once(engine, definition, saved_state={"next_page": 1}))
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await commit_step_started.wait()
            run_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run_task
        return await read_rows_of(engine, job_records), await read_host_app_texts(engine)

    [record], host_app_texts = asyncio.run(cancel_during_step())

    assert (record["status"], record["saved_state"]) == ("running", {"next_page": 1})
    assert host_app_texts == []


@pytest.mark.main_case
def test_error_of_hook_at_checkpoint_undoes_step(engine: AsyncEngine):
    # The status and the count of finished job iterations, at each call
    progress_at_hook_calls = []

    async def fail_at_checkpoint(*, job_id: UUID, tenant: str, session: AsyncSession) -> None:
        finished_iterations_count, status = (
            await session.execute(select(job_records.c.finished_iterations_count, job_records.c.status))
        ).one()
        progress_at_hook_calls.append((status, finished_iterations_count))
        if len(progress_at_hook_calls) == 2:
            raise PermanentError(reason="not-from-a-job-iteration")

    async def run_and_read():
        record = (
            await run_once(
                engine,
                ImportWithSteps(make_iteration_with_commit_step(Continue, write_row)),
                publishing_hook=fail_at_checkpoint,
                is_watched=True,
                temporary_errors_count=2,
                saved_state={"next_page": 1},
            )
        ).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    # The begin, the checkpoint and the yield
    assert progress_at_hook_calls == [("running", 0), ("running", 1), ("pending", 0)]
    assert (record["status"], record["last_error_kind"]) == ("pending", "unexpected")
    assert (record["saved_state"], record["temporary_errors_count"]) == ({"next_page": 1}, 3)
    assert host_app_texts == []


# ---- Side cases ----


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("result_class", "name_of_write", "written_status"),
    [
        pytest.param(Continue, "write_checkpoint", "running", id="checkpoint"),
        pytest.param(Finish, "write_ending", "succeeded", id="ending"),
    ],
)
def test_run_stops_when_permit_is_lost_after_commit_whose_result_was_lost(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    result_class: type[Continue[Any]] | type[Finish[Any]],
    name_of_write: str,
    written_status: str,
):
    original_write = getattr(RunWriter, name_of_write)

    async def commit_and_lose_connection_and_permit(*args: Any, **kwargs: Any) -> None:
        # The connection is back for the writes after this one.
        monkeypatch.setattr(RunWriter, name_of_write, original_write)
        await original_write(*args, **kwargs)
        async with engine.begin() as connection:
            # As a rescue does it: another Procrastinate job gets a permit with a higher number.
            await connection.execute(update(job_records).values(fencing_token=job_records.c.fencing_token + 1))
            await connection.execute(delete(permits))
        raise ConnectionError("the connection broke during the commit")

    monkeypatch.setattr(RunWriter, name_of_write, commit_and_lose_connection_and_permit)
    definition = ImportWithSteps(make_iteration_with_commit_step(result_class, write_row), finish)

    async def run_and_read():
        run = await run_once(engine, definition, tenant="acme", procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN)
        return run.job_id, run.record, await read_host_app_texts(engine)

    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        job_id, record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["temporary_errors_count"]) == (written_status, 0)
    assert len(definition.received_states) == 1
    assert host_app_texts == [STEP_ROW_TEXT]
    job_description = f"the submitted job {job_id} of `import-with-steps` for the tenant acme"
    assert [log_record.getMessage() for log_record in caplog.records] == [
        (
            f"The Procrastinate job {RUN_ONCE_PROCRASTINATE_JOB_ID} stops without writing, since it lost its permit for"
            f" {job_description}"
        ),
        f"A write of {job_description} had failed before the permit was lost",
    ]


@pytest.mark.side_case
@pytest.mark.parametrize(
    "temporary_errors_count",
    # The limit is 5.
    [pytest.param(0, id="yield"), pytest.param(4, id="ending-at-limit")],
)
def test_error_of_write_is_logged_when_permit_is_lost_too(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    temporary_errors_count: int,
):
    error_of_write = ConnectionError("the connection broke")

    async def lose_permit_and_fail(*args: Any, **kwargs: Any) -> None:
        async with engine.begin() as connection:
            await connection.execute(delete(permits))
        raise error_of_write

    monkeypatch.setattr(RunWriter, "write_checkpoint", lose_permit_and_fail)

    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        run = asyncio.run(
            run_once(
                engine,
                ImportWithSteps(make_iteration_with_commit_step(Continue, write_row)),
                tenant="acme",
                procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN,
                temporary_errors_count=temporary_errors_count,
            )
        )

    assert run.record["status"] == "running"
    job_description = f"the submitted job {run.job_id} of `import-with-steps` for the tenant acme"
    [permit_log_record, error_log_record] = caplog.records
    assert permit_log_record.getMessage() == (
        f"The Procrastinate job {RUN_ONCE_PROCRASTINATE_JOB_ID} stops without writing, since it lost its permit for"
        f" {job_description}"
    )
    assert (error_log_record.levelno, error_log_record.getMessage()) == (
        logging.ERROR,
        f"A write of {job_description} had failed before the permit was lost",
    )
    assert error_log_record.exc_info is not None
    assert error_log_record.exc_info[1] is error_of_write


@pytest.mark.side_case
def test_error_of_done_work_in_ending_keeps_step(engine: AsyncEngine):
    async def run_and_read():
        record = (
            await run_once(
                engine,
                ImportWithFailingDoneWork(make_iteration_with_commit_step(Finish, write_row)),
                done_count=4,
                total_count=9,
            )
        ).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["done_count"], record["total_count"]) == ("succeeded", 4, 9)
    assert host_app_texts == [STEP_ROW_TEXT]


@pytest.mark.side_case
@IN_CHECKPOINT_AND_ENDING
def test_step_with_unstorable_state_never_runs(
    engine: AsyncEngine, result_class: type[Continue[Any]] | type[Finish[Any]]
):
    received_sessions = []

    async def note_session(session: AsyncSession) -> None:
        received_sessions.append(session)

    definition = ImportWithSteps(go_on, make_step_with_result(result_class(UNSTORABLE_STATE, commit_step=note_session)))

    record = asyncio.run(run_once(engine, definition)).record

    assert received_sessions == []
    assert (record["status"], record["last_error_kind"]) == ("pending", "unexpected")
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 2}, 1)


# A worker that stops would otherwise wait for one more job iteration.
@pytest.mark.side_case
def test_stop_flag_is_read_after_checkpoint_of_step(engine: AsyncEngine):
    async def run_and_read():
        record = (
            await run_once(
                engine, ImportWithSteps(make_iteration_with_commit_step(Continue, write_row)), should_stop=lambda: True
            )
        ).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["last_error_kind"]) == ("pending", None)
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 2}, 1)
    assert host_app_texts == [STEP_ROW_TEXT]


@pytest.mark.side_case
def test_step_runs_again_after_error_of_hook_in_ending(engine: AsyncEngine):
    commit_step_calls = []

    async def note_call_and_write_row(session: AsyncSession) -> None:
        commit_step_calls.append("called")
        await write_row(session)

    async def fail_at_ending(*, job_id: UUID, tenant: str, session: AsyncSession) -> None:
        if await session.scalar(select(job_records.c.status)) == "succeeded":
            raise RuntimeError("the hook failed")

    async def run_and_read():
        record = (
            await run_once(
                engine,
                ImportWithSteps(make_iteration_with_commit_step(Finish, note_call_and_write_row)),
                publishing_hook=fail_at_ending,
                is_watched=True,
            )
        ).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["finished_iterations_count"]) == ("succeeded", 1)
    assert commit_step_calls == ["called", "called"]
    assert host_app_texts == [STEP_ROW_TEXT]


@pytest.mark.side_case
def test_constraint_that_step_breaks_at_commit_of_ending_makes_job_iteration_run_again(engine: AsyncEngine):
    commit_step_calls = []

    async def note_call_and_break_constraint(session: AsyncSession) -> None:
        commit_step_calls.append("called")
        await break_deferred_constraint(session)

    async def write_hook_row(*, job_id: UUID, tenant: str, session: AsyncSession) -> None:
        await write_host_app_row(session, "from hook")

    async def run_and_read():
        record = (
            await run_once(
                engine,
                ImportWithSteps(make_iteration_with_commit_step(Finish, note_call_and_break_constraint)),
                publishing_hook=write_hook_row,
                is_watched=True,
                saved_state={"next_page": 1},
            )
        ).record
        return record, await read_host_app_texts(engine)

    record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["last_error_kind"]) == ("pending", "unexpected")
    assert (record["saved_state"], record["temporary_errors_count"]) == ({"next_page": 1}, 1)
    # With the hook, and then without it, since the hook could have broken the constraint
    assert commit_step_calls == ["called", "called"]
    # The begin and the yield
    assert host_app_texts == ["from hook", "from hook"]
