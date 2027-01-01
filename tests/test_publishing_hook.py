"""Tests of the publishing hook: the writes that it hears of, their transactions, and the effects of its errors.

Docs: architecture/jobs/observability.md#progress
Docs: architecture/jobs/observability.md#logs
Docs: architecture/setup.md#sessions-and-transactions
"""

import asyncio
import logging
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import registry

from crm_jobs import ImportWatchedContacts, ImportWithSteps, Step, finish, go_on, make_failing_step
from database_rows import LARGEST_BIGINT, read_rows_of
from host_code import (
    HookPart,
    RowWritingHook,
    await_cancelled_task,
    break_deferred_constraint,
    commit_with_statement,
    host_app_rows,
    ignore_database_error,
    read_host_app_texts,
    run_failing_statement,
    swallow_cancellation_in_host_code,
    wait_for_cancellation_in_host_code,
)
from job_runs import (
    EACH_TIME_CHECKPOINT_SETTINGS,
    ONE_SECOND_TIMEOUT_SETTINGS,
    RETRY_SETTINGS,
    make_job_scheduler,
    run_once,
    submit_import,
)
from procrastinate_iteration._internal.storage.tables import job_records, permits
from procrastinate_iteration.errors import CallOutcome, JobSchedulerError, PermanentError, TemporaryError
from procrastinate_iteration.job_context import RunningJobContext, get_running_job_context
from procrastinate_iteration.scheduler import JobScheduler
from procrastinate_iteration.submitted_jobs import SubmitAccepted, SubmitAnswer
from times import WAIT_TIMEOUT_S

TEMPORARY_ERROR = TemporaryError(outcome=CallOutcome.UNKNOWN)


class HostAppRow:
    """A row of the host app's table as an object, which its session writes at a flush."""

    def __init__(self, text: str | None) -> None:
        self.text = text


registry().map_imperatively(HostAppRow, host_app_rows)


async def raise_error(session: AsyncSession) -> None:
    raise RuntimeError("the hook failed")


async def raise_permanent_error(session: AsyncSession) -> None:
    raise PermanentError(reason="not-from-a-job-iteration")


async def add_refused_object(session: AsyncSession) -> None:
    session.add(HostAppRow(text=None))


async def wait_in_statement(session: AsyncSession) -> None:
    await session.execute(text("SELECT pg_sleep(600)"))


def make_hook_failure_log_message(job_id: UUID) -> str:
    return f"The publishing hook failed for the submitted job {job_id} of `import-with-steps` for the tenant acme"


# ---- Main cases ----


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("steps", "stored_values", "expected_texts"),
    [
        pytest.param(
            [go_on, make_failing_step(TEMPORARY_ERROR)],
            {},
            ["running after 0", "running after 1", "pending after 1"],
            id="begin-checkpoint-and-yield",
        ),
        pytest.param([finish], {}, ["running after 0", "succeeded after 1"], id="ending"),
        pytest.param(
            [],
            {"running_time_seconds": ImportWithSteps.running_time_limit_seconds},
            ["failed after 0"],
            id="ending-at-begin",
        ),
    ],
)
def test_hook_hears_of_each_write_of_watched_job_in_its_transaction(
    engine: AsyncEngine, steps: list[Step], stored_values: dict[str, Any], expected_texts: list[str]
):
    publishing_hook = RowWritingHook()

    async def run_and_read():
        job_id = (
            await run_once(
                engine,
                ImportWithSteps(*steps),
                settings=EACH_TIME_CHECKPOINT_SETTINGS,
                publishing_hook=publishing_hook,
                tenant="acme",
                is_watched=True,
                **stored_values,
            )
        ).job_id
        return job_id, await read_host_app_texts(engine)

    job_id, host_app_texts = asyncio.run(run_and_read())

    assert host_app_texts == expected_texts
    assert publishing_hook.calls == [(job_id, "acme")] * len(expected_texts)


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("should_commit", "expected_texts"),
    [pytest.param(True, ["pending after 0"], id="commit"), pytest.param(False, [], id="rollback")],
)
def test_row_of_hook_in_submit_shares_fate_of_transaction_of_caller(
    engine: AsyncEngine, should_commit: bool, expected_texts: list[str]
):
    async def submit_and_read():
        async with (
            make_job_scheduler(engine, ImportWatchedContacts(), publishing_hook=RowWritingHook()) as job_scheduler,
            AsyncSession(engine) as session,
        ):
            await submit_import(job_scheduler, definition_class=ImportWatchedContacts, session=session)
            await (session.commit() if should_commit else session.rollback())
        return await read_host_app_texts(engine)

    host_app_texts = asyncio.run(submit_and_read())

    assert host_app_texts == expected_texts


@pytest.mark.main_case
@pytest.mark.parametrize(
    "end_transaction",
    [
        pytest.param(AsyncSession.commit, id="session"),
        pytest.param(commit_with_statement, id="statement"),
    ],
)
def test_hook_that_ends_transaction_of_caller_is_refused(engine: AsyncEngine, end_transaction: HookPart):
    publishing_hook = RowWritingHook({"pending after 0": end_transaction})

    async def submit_with_session():
        async with (
            make_job_scheduler(engine, ImportWatchedContacts(), publishing_hook=publishing_hook) as job_scheduler,
            AsyncSession(engine) as session,
        ):
            await submit_import(job_scheduler, definition_class=ImportWatchedContacts, session=session)

    with pytest.raises(JobSchedulerError) as error_info:
        asyncio.run(submit_with_session())

    assert str(error_info.value) == "The host app's code ended the transaction of the session that it got"


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("last_part", "error_class"),
    [
        pytest.param(raise_permanent_error, PermanentError, id="typed-error"),
        pytest.param(break_deferred_constraint, IntegrityError, id="deferred-constraint"),
    ],
)
def test_error_of_hook_at_begin_is_unexpected_error_of_run(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, last_part: HookPart, error_class: type[Exception]
):
    definition = ImportWithSteps()

    async def run_and_read():
        run = await run_once(
            engine,
            definition,
            settings=RETRY_SETTINGS,
            publishing_hook=RowWritingHook({"running after 0": last_part}),
            tenant="acme",
            is_watched=True,
            saved_state={"next_page": 5},
        )
        return (
            run.job_id,
            run.record,
            run.entries,
            await read_rows_of(engine, permits),
            await read_host_app_texts(engine),
        )

    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        job_id, record, entries, permit_rows, host_app_texts = asyncio.run(run_and_read())

    assert definition.received_states == []
    assert (record["status"], record["pending_reason"]) == ("pending", "retry-time")
    assert (record["last_error_kind"], record["temporary_errors_count"]) == ("unexpected", 1)
    assert (record["procrastinate_jobs_count"], record["runs_without_progress_count"]) == (1, 1)
    assert record["saved_state"] == {"next_page": 5}
    assert (len(entries), permit_rows) == (1, [])
    # Only the row of the yield. The one of the begin is undone.
    assert host_app_texts == ["pending after 0"]
    [error_line, start_line, yield_line] = caplog.records
    assert (error_line.levelno, error_line.getMessage()) == (logging.ERROR, make_hook_failure_log_message(job_id))
    assert error_line.exc_info is not None
    assert isinstance(error_line.exc_info[1], error_class)
    assert start_line.getMessage() == f"The submitted job {job_id} of `import-with-steps` for the tenant acme started"
    assert yield_line.getMessage() == (
        f"The submitted job {job_id} of `import-with-steps` for the tenant acme yielded for"
        f" {RETRY_SETTINGS.job_retry_first_delay_seconds}.0 seconds after an error of the kind: unexpected"
    )
    # The error line has the traceback.
    assert yield_line.exc_info is None


# A hook that always fails would otherwise make the submitted job start again and again.
@pytest.mark.main_case
def test_error_of_hook_at_begin_counts_toward_limit(engine: AsyncEngine):
    run = asyncio.run(
        run_once(
            engine,
            ImportWithSteps(),
            publishing_hook=RowWritingHook({"running after 0": raise_error}),
            is_watched=True,
            procrastinate_jobs_count=4,
            # The limit is 5.
            temporary_errors_count=4,
        )
    )

    assert (run.record["status"], run.record["end_limit_name"]) == ("failed", "temporary-errors")
    assert run.record["procrastinate_jobs_count"] == 5
    assert run.entries == []


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("last_part", "error_class"),
    [
        pytest.param(raise_permanent_error, PermanentError, id="typed-error"),
        pytest.param(run_failing_statement, DBAPIError, id="database-error"),
        pytest.param(ignore_database_error, JobSchedulerError, id="ignored-database-error"),
        pytest.param(add_refused_object, DBAPIError, id="refused-object"),
        pytest.param(await_cancelled_task, JobSchedulerError, id="cancelled-task"),
    ],
)
def test_error_of_hook_at_checkpoint_is_unexpected_error_that_keeps_job_iteration(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, last_part: HookPart, error_class: type[Exception]
):
    async def run_and_read():
        run = await run_once(
            engine,
            ImportWithSteps(go_on),
            settings=EACH_TIME_CHECKPOINT_SETTINGS,
            publishing_hook=RowWritingHook({"running after 1": last_part}),
            tenant="acme",
            is_watched=True,
        )
        return run.job_id, run.record, await read_host_app_texts(engine)

    job_id, record, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["pending_reason"]) == ("pending", "retry-time")
    assert (record["last_error_kind"], record["temporary_errors_count"]) == ("unexpected", 1)
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 2}, 1)
    assert host_app_texts == ["running after 0", "pending after 1"]
    [log_record] = caplog.records
    assert (log_record.levelno, log_record.getMessage()) == (logging.ERROR, make_hook_failure_log_message(job_id))
    assert log_record.exc_info is not None
    assert isinstance(log_record.exc_info[1], error_class)


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("last_part", "error_class"),
    [
        pytest.param(raise_error, RuntimeError, id="error"),
        # Only the commit checks the constraint.
        pytest.param(break_deferred_constraint, IntegrityError, id="deferred-constraint"),
    ],
)
@pytest.mark.parametrize(
    ("steps", "stored_values", "expected_status", "expected_texts"),
    [
        pytest.param([make_failing_step(TEMPORARY_ERROR)], {}, "pending", ["running after 0"], id="yield"),
        pytest.param(
            [make_failing_step(PermanentError(reason="list-deleted"))], {}, "failed", ["running after 0"], id="ending"
        ),
        pytest.param(
            [], {"running_time_seconds": ImportWithSteps.running_time_limit_seconds}, "failed", [], id="ending-at-begin"
        ),
    ],
)
def test_yield_and_ending_are_written_without_hook_after_its_error(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    last_part: HookPart,
    error_class: type[Exception],
    steps: list[Step],
    stored_values: dict[str, Any],
    expected_status: str,
    expected_texts: list[str],
):
    publishing_hook = RowWritingHook({f"{expected_status} after 0": last_part})

    async def run_and_read():
        run = await run_once(
            engine,
            ImportWithSteps(*steps),
            publishing_hook=publishing_hook,
            tenant="acme",
            is_watched=True,
            **stored_values,
        )
        return (
            run.job_id,
            run.record,
            run.entries,
            await read_rows_of(engine, permits),
            await read_host_app_texts(engine),
        )

    job_id, record, entries, permit_rows, host_app_texts = asyncio.run(run_and_read())

    assert (record["status"], record["procrastinate_jobs_count"]) == (expected_status, 1)
    assert (len(entries), permit_rows) == (1 if expected_status == "pending" else 0, [])
    assert host_app_texts == expected_texts
    # The second attempt does not call it.
    assert len(publishing_hook.calls) == len(expected_texts) + 1
    [log_record] = caplog.records
    assert (log_record.levelno, log_record.getMessage()) == (logging.ERROR, make_hook_failure_log_message(job_id))
    assert log_record.exc_info is not None
    assert isinstance(log_record.exc_info[1], error_class)


@pytest.mark.main_case
@pytest.mark.parametrize(
    "last_part",
    [
        pytest.param(swallow_cancellation_in_host_code, id="swallows-cut"),
        pytest.param(wait_in_statement, id="in-statement"),
    ],
)
def test_hook_over_its_time_is_cut_and_ending_is_written(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, last_part: HookPart
):
    async def run_and_read():
        run = await run_once(
            engine,
            ImportWithSteps(finish),
            settings=ONE_SECOND_TIMEOUT_SETTINGS,
            publishing_hook=RowWritingHook({"succeeded after 1": last_part}),
            tenant="acme",
            is_watched=True,
        )
        return run.job_id, run.record, await read_host_app_texts(engine)

    job_id, record, host_app_texts = asyncio.run(run_and_read())

    assert record["status"] == "succeeded"
    assert host_app_texts == ["running after 0"]
    [log_record] = caplog.records
    assert log_record.getMessage() == make_hook_failure_log_message(job_id)
    assert log_record.exc_info is not None
    assert str(log_record.exc_info[1]) == (
        "The host app's code in a transaction ran for longer than it may (timeout in seconds: 1)"
    )


@pytest.mark.main_case
@pytest.mark.parametrize(
    "last_part",
    [
        pytest.param(wait_for_cancellation_in_host_code, id="lets-it-through"),
        pytest.param(swallow_cancellation_in_host_code, id="swallows-it"),
    ],
)
def test_cancellation_from_outside_during_hook_writes_nothing(engine: AsyncEngine, last_part: HookPart):
    async def cancel_during_hook():
        hook_started = asyncio.Event()

        async def start_waiting(session: AsyncSession) -> None:
            hook_started.set()
            await last_part(session)

        run_task = asyncio.create_task(
            run_once(
                engine,
                ImportWithSteps(finish),
                publishing_hook=RowWritingHook({"succeeded after 1": start_waiting}),
                is_watched=True,
            )
        )
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await hook_started.wait()
            run_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run_task
        return await read_rows_of(engine, job_records), await read_host_app_texts(engine)

    [record], host_app_texts = asyncio.run(cancel_during_hook())

    assert (record["status"], record["finished_iterations_count"]) == ("running", 0)
    assert host_app_texts == ["running after 0"]


# ---- Side cases ----


@pytest.mark.side_case
def test_hook_hears_nothing_of_job_that_is_not_watched(engine: AsyncEngine):
    publishing_hook = RowWritingHook()

    record = asyncio.run(
        run_once(
            engine,
            ImportWithSteps(go_on, finish),
            settings=EACH_TIME_CHECKPOINT_SETTINGS,
            publishing_hook=publishing_hook,
            is_watched=False,
        )
    ).record

    assert record["status"] == "succeeded"
    assert publishing_hook.calls == []


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("last_part", "error_text"),
    [
        pytest.param(
            ignore_database_error,
            "The host app's code ignored an error of the database, so its transaction is lost",
            id="ignored-database-error",
        ),
        pytest.param(
            await_cancelled_task,
            "The host app's code waited for something that was cancelled",
            id="cancelled-task",
        ),
    ],
)
def test_error_of_package_about_hook_in_submit_reaches_caller(
    engine: AsyncEngine, last_part: HookPart, error_text: str
):
    publishing_hook = RowWritingHook({"pending after 0": last_part})

    async def submit_and_read():
        async with make_job_scheduler(
            engine, ImportWatchedContacts(), publishing_hook=publishing_hook
        ) as job_scheduler:
            with pytest.raises(JobSchedulerError) as error_info:
                await submit_import(job_scheduler, definition_class=ImportWatchedContacts)
        return str(error_info.value), await read_rows_of(engine, job_records)

    raised_text, records = asyncio.run(submit_and_read())

    assert raised_text == error_text
    assert records == []


# A caller that turns autoflush off decides itself when its objects are written.
@pytest.mark.side_case
def test_session_without_autoflush_is_not_flushed_after_hook(engine: AsyncEngine):
    publishing_hook = RowWritingHook({"pending after 0": add_refused_object})

    async def submit_with_session():
        async with (
            make_job_scheduler(engine, ImportWatchedContacts(), publishing_hook=publishing_hook) as job_scheduler,
            AsyncSession(engine, autoflush=False) as session,
        ):
            answer = await submit_import(job_scheduler, definition_class=ImportWatchedContacts, session=session)
            return answer, len(session.new)

    answer, unflushed_objects_count = asyncio.run(submit_with_session())

    assert isinstance(answer, SubmitAccepted)
    assert unflushed_objects_count == 1


@pytest.mark.side_case
def test_hook_runs_in_submit_of_task_that_was_cancelled_before(engine: AsyncEngine):
    async def submit_after_cancellation(job_scheduler: JobScheduler) -> SubmitAnswer:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return await submit_import(job_scheduler, definition_class=ImportWatchedContacts)
        raise AssertionError("Nothing sets the event")

    async def cancel_and_read():
        async with make_job_scheduler(
            engine, ImportWatchedContacts(), publishing_hook=RowWritingHook()
        ) as job_scheduler:
            caller = asyncio.create_task(submit_after_cancellation(job_scheduler))
            # The task waits before it is cancelled.
            await asyncio.sleep(0)
            caller.cancel()
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                answer = await caller
        return answer, await read_host_app_texts(engine)

    answer, host_app_texts = asyncio.run(cancel_and_read())

    assert isinstance(answer, SubmitAccepted)
    assert host_app_texts == ["pending after 0"]


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("stored_values", "row_text"),
    [
        pytest.param({}, "running after 0", id="begin"),
        pytest.param(
            {"running_time_seconds": ImportWithSteps.running_time_limit_seconds}, "failed after 0", id="ending-at-begin"
        ),
    ],
)
def test_hook_at_begin_and_its_error_line_have_context_of_running_job(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, stored_values: dict[str, Any], row_text: str
):
    noted_contexts: list[RunningJobContext | None] = []

    def note_context_of_error_line(log_record: logging.LogRecord) -> bool:
        noted_contexts.append(get_running_job_context())
        return True

    async def note_context_and_fail(session: AsyncSession) -> None:
        noted_contexts.append(get_running_job_context())
        raise RuntimeError("the hook failed")

    async def run_and_read_context():
        job_id = (
            await run_once(
                engine,
                ImportWithSteps(),
                publishing_hook=RowWritingHook({row_text: note_context_and_fail}),
                tenant="acme",
                is_watched=True,
                request_id="request-1",
                **stored_values,
            )
        ).job_id
        return job_id, get_running_job_context()

    # A filter runs while the line is logged, so it sees the context of that moment. True keeps the line.
    caplog.handler.addFilter(note_context_of_error_line)
    try:
        with caplog.at_level(logging.ERROR, logger="procrastinate_iteration"):
            job_id, context_afterwards = asyncio.run(run_and_read_context())
    finally:
        caplog.handler.removeFilter(note_context_of_error_line)

    expected_context = RunningJobContext(
        tenant="acme", job_id=job_id, job_definition_name="import-with-steps", request_id="request-1"
    )
    # The context in the hook, then the one of its error line
    assert noted_contexts == [expected_context, expected_context]
    assert context_afterwards is None


@pytest.mark.side_case
def test_database_error_of_ending_is_no_error_of_hook(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    publishing_hook = RowWritingHook()

    async def run_and_read():
        with pytest.raises(DBAPIError):
            await run_once(
                engine,
                ImportWithSteps(finish),
                publishing_hook=publishing_hook,
                tenant="acme",
                is_watched=True,
                # The database refuses the next count.
                finished_iterations_count=LARGEST_BIGINT,
            )
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(run_and_read())

    assert record["status"] == "running"
    # The begin
    assert len(publishing_hook.calls) == 1
    assert [log_record.getMessage() for log_record in caplog.records] == [
        (
            f"The ending of the submitted job {record['id']} of `import-with-steps` for the tenant acme could not be"
            " written"
        )
    ]
