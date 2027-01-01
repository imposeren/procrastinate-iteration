"""Tests of the loop's calls to the usage guard, before and after a job iteration.

Docs: architecture/jobs/loop.md#between-two-job-iterations
Docs: architecture/jobs/loop.md#yields
Docs: architecture/usage-guard.md#reservations
Docs: architecture/usage-guard.md#errors-of-a-usage-guard
Docs: architecture/setup.md#the-usage-guards-calls
"""

import asyncio
import logging
from collections.abc import Sequence
from datetime import timedelta

import pytest
from sqlalchemy import URL, select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from typing_extensions import override

from crm_jobs import (
    UNSTORABLE_STATE,
    ImportDealsWithSteps,
    ImportInput,
    ImportState,
    ImportWithSteps,
    ReportOperation,
    ReserveOperation,
    ReservingUsageGuard,
    SettleOperation,
    Step,
    UsageGuardOperation,
    finish,
    go_on,
    make_failing_step,
    swallow_cancellation,
    wait_for_cancellation,
)
from database_rows import insert_dispatched_job, read_procrastinate_jobs, read_rows_of
from host_code import swallow_cancellation_in_host_code, wait_for_cancellation_in_host_code
from job_runs import (
    JOBS_COUNT_AFTER_FIRST_RUN,
    ONE_SECOND_TIMEOUT_SETTINGS,
    RETRY_SETTINGS,
    SHORT_USAGE_GUARD_TIME_SETTINGS,
    make_job_runner,
    run_once,
    should_stop_by_default,
)
from procrastinate_iteration._internal.loop.iteration_runner import JobIterationRunner
from procrastinate_iteration._internal.storage.tables import job_records, permits, waiting_entries, wake_ups
from procrastinate_iteration.definitions import Continue, IterationResult, JobIterationContext
from procrastinate_iteration.errors import CallOutcome, PermanentError, TemporaryError
from procrastinate_iteration.usage_guard import Caller, NotNow, RecordedCall, UsageItem
from times import POLL_INTERVAL_S, RETRY_AT, WAIT_TIMEOUT_S

FINISHED_CALL = RecordedCall(operation_code="crm.deals_page")
"""What the recorder notes of a call that succeeded."""

LIST_DELETED_ERROR = PermanentError(reason="list-deleted")


class ImportWithFailingUsageItems(ImportWithSteps):
    @override
    def get_iteration_usage_items(self, state: ImportState, job_input: ImportInput) -> Sequence[UsageItem]:
        raise RuntimeError("the usage items failed")


async def call_and_wait(state: ImportState, context: JobIterationContext[ImportInput]) -> IterationResult[ImportState]:
    """Finish one call, and run until something cancels the job iteration."""
    with context.call_recorder.record("crm.deals_page"):
        pass
    return await wait_for_cancellation(state, context)


async def wait_in_call(state: ImportState, context: JobIterationContext[ImportInput]) -> IterationResult[ImportState]:
    """Start a call that is open until something cancels the job iteration."""
    with context.call_recorder.record("crm.deals_page"):
        return await wait_for_cancellation(state, context)


async def call_and_go_on(state: ImportState, context: JobIterationContext[ImportInput]) -> IterationResult[ImportState]:
    with context.call_recorder.record("crm.deals_page"):
        pass
    return await go_on(state, context)


async def call_and_finish(
    state: ImportState, context: JobIterationContext[ImportInput]
) -> IterationResult[ImportState]:
    with context.call_recorder.record("crm.deals_page"):
        pass
    return await finish(state, context)


async def fail_in_call(state: ImportState, context: JobIterationContext[ImportInput]) -> IterationResult[ImportState]:
    with context.call_recorder.record("crm.deals_page"):
        raise LIST_DELETED_ERROR


def make_caller(caller_key: object) -> Caller:
    return Caller(is_latency_sensitive=True, key=str(caller_key))


# ---- Main cases ----


@pytest.mark.main_case
def test_usage_guard_reserves_before_each_job_iteration_and_settles_after_it(engine: AsyncEngine):
    usage_guard = ReservingUsageGuard()

    run = asyncio.run(
        run_once(
            engine,
            ImportDealsWithSteps(call_and_go_on, call_and_finish),
            usage_guard=usage_guard,
            tenant="acme",
            job_input={"page_count": 5},
        )
    )

    assert run.record["status"] == "succeeded"
    assert run.record["external_calls_count"] == 2
    assert usage_guard.operations == [
        ReserveOperation(
            tenant="acme", caller=make_caller(run.job_id), items=[UsageItem(operation_code="crm.deals_page", count=5)]
        ),
        SettleOperation(reservation=ReservingUsageGuard.DEFAULT_RESERVATION, calls=(FINISHED_CALL,)),
        ReserveOperation(
            tenant="acme", caller=make_caller(run.job_id), items=[UsageItem(operation_code="crm.deals_page", count=4)]
        ),
        SettleOperation(reservation=ReservingUsageGuard.DEFAULT_RESERVATION, calls=(FINISHED_CALL,)),
    ]


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("step", "expected_calls"),
    [
        pytest.param(finish, (), id="finished-without-call"),
        pytest.param(
            fail_in_call, (RecordedCall(operation_code="crm.deals_page", error=LIST_DELETED_ERROR),), id="failed-call"
        ),
        pytest.param(make_failing_step(LIST_DELETED_ERROR), None, id="failed-without-call"),
        pytest.param(swallow_cancellation, None, id="cut-without-call-returns-result"),
    ],
)
def test_reservation_is_settled_with_noted_calls(
    engine: AsyncEngine, step: Step, expected_calls: tuple[RecordedCall, ...] | None
):
    usage_guard = ReservingUsageGuard()

    asyncio.run(
        run_once(engine, ImportDealsWithSteps(step), settings=ONE_SECOND_TIMEOUT_SETTINGS, usage_guard=usage_guard)
    )

    assert usage_guard.operations[1:] == [
        SettleOperation(reservation=ReservingUsageGuard.DEFAULT_RESERVATION, calls=expected_calls)
    ]


@pytest.mark.main_case
def test_calls_without_usage_items_are_reported(engine: AsyncEngine):
    usage_guard = ReservingUsageGuard()

    job_id = asyncio.run(run_once(engine, ImportWithSteps(fail_in_call), usage_guard=usage_guard, tenant="acme")).job_id

    failed_call = RecordedCall(operation_code="crm.deals_page", error=LIST_DELETED_ERROR)
    assert usage_guard.operations == [ReportOperation(tenant="acme", caller=make_caller(job_id), calls=(failed_call,))]


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("definition_class", "operation_name", "error", "error_text"),
    [
        pytest.param(
            ImportDealsWithSteps,
            "settle",
            ConnectionError("its store is away"),
            "its store is away",
            id="settle-error",
        ),
        pytest.param(
            ImportWithSteps, "report", ConnectionError("its store is away"), "its store is away", id="report-error"
        ),
        # Such as from a cancelled task inside the usage guard
        pytest.param(
            ImportDealsWithSteps,
            "settle",
            asyncio.CancelledError(),
            "The usage guard waited for something that was cancelled",
            id="settle-cancellation-of-its-own",
        ),
    ],
)
def test_error_of_settle_or_report_is_logged_and_loop_goes_on(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    definition_class: type[ImportWithSteps],
    operation_name: str,
    error: BaseException,
    error_text: str,
):
    definition = definition_class(call_and_finish)

    run = asyncio.run(
        run_once(engine, definition, usage_guard=ReservingUsageGuard(settle_or_report_error=error), tenant="acme")
    )

    assert run.record["status"] == "succeeded"
    [log_record] = caplog.records
    assert log_record.levelno == logging.ERROR
    assert log_record.getMessage() == (
        f"The usage guard failed in `{operation_name}` for the submitted job {run.job_id} of `{definition.name}` for"
        " the tenant acme"
    )
    assert log_record.exc_info is not None
    assert str(log_record.exc_info[1]) == error_text


@pytest.mark.main_case
def test_settle_over_its_time_is_logged_and_loop_goes_on(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    usage_guard = ReservingUsageGuard()

    async def call_and_finish_before_hang(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        # From here on, the usage guard is only told of the calls.
        usage_guard.before_answer = wait_for_cancellation_in_host_code
        return await call_and_finish(state, context)

    definition = ImportDealsWithSteps(call_and_finish_before_hang)

    async def run_in_time():
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            return await run_once(
                engine,
                definition,
                settings=SHORT_USAGE_GUARD_TIME_SETTINGS,
                usage_guard=usage_guard,
                tenant="acme",
            )

    run = asyncio.run(run_in_time())

    assert run.record["status"] == "succeeded"
    [log_record] = caplog.records
    assert (log_record.levelno, log_record.getMessage()) == (
        logging.ERROR,
        (
            f"The usage guard failed in `settle` for the submitted job {run.job_id} of `import-deals-with-steps`"
            " for the tenant acme"
        ),
    )
    assert log_record.exc_info is not None
    assert str(log_record.exc_info[1]) == "The usage guard took longer than 0.1 seconds for a call"


@pytest.mark.main_case
def test_reserve_over_its_time_is_unexpected_error(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    definition = ImportDealsWithSteps()
    usage_guard = ReservingUsageGuard(before_answer=wait_for_cancellation_in_host_code)

    async def run_in_time():
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            return await run_once(
                engine,
                definition,
                settings=SHORT_USAGE_GUARD_TIME_SETTINGS,
                usage_guard=usage_guard,
                tenant="acme",
            )

    run = asyncio.run(run_in_time())

    assert definition.received_states == []
    assert (run.record["status"], run.record["pending_reason"]) == ("pending", "retry-time")
    assert (run.record["last_error_kind"], run.record["temporary_errors_count"]) == ("unexpected", 1)
    [log_record] = caplog.records
    assert log_record.getMessage() == (
        f"The usage guard failed in `reserve` for the submitted job {run.job_id} of `import-deals-with-steps` for the"
        " tenant acme"
    )
    assert log_record.exc_info is not None
    assert str(log_record.exc_info[1]) == "The usage guard took longer than 0.1 seconds for a call"


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("reserve_answer", "error_text"),
    [
        pytest.param(ConnectionError("its store is away"), "its store is away", id="error"),
        pytest.param(None, "Expected code to be unreachable, but got: None", id="no-answer"),
    ],
)
def test_error_of_reserve_is_logged_and_is_unexpected_error(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, reserve_answer: object, error_text: str
):
    definition = ImportDealsWithSteps()
    usage_guard = ReservingUsageGuard(reserve_answer)

    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        run = asyncio.run(
            run_once(
                engine,
                definition,
                usage_guard=usage_guard,
                tenant="acme",
                procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN,
            )
        )
    [entry] = run.entries

    assert definition.received_states == []
    assert (run.record["status"], run.record["pending_reason"]) == ("pending", "retry-time")
    assert (run.record["last_error_kind"], run.record["temporary_errors_count"]) == ("unexpected", 1)
    assert entry["due_at"] - entry["entered_at"] == timedelta(seconds=RETRY_SETTINGS.job_retry_first_delay_seconds)
    assert [type(operation) for operation in usage_guard.operations] == [ReserveOperation]
    [error_log_record, yield_log_record] = caplog.records
    assert error_log_record.levelno == logging.ERROR
    assert error_log_record.getMessage() == (
        f"The usage guard failed in `reserve` for the submitted job {run.job_id} of `import-deals-with-steps` for the"
        " tenant acme"
    )
    assert error_log_record.exc_info is not None
    assert str(error_log_record.exc_info[1]) == error_text
    assert yield_log_record.levelno == logging.INFO
    assert yield_log_record.getMessage() == (
        f"The submitted job {run.job_id} of `import-deals-with-steps` for the tenant acme yielded for"
        f" {RETRY_SETTINGS.job_retry_first_delay_seconds}.0 seconds after an error of the kind: unexpected"
    )
    # The line of the error has the traceback.
    assert yield_log_record.exc_info is None


@pytest.mark.main_case
def test_not_now_makes_submitted_job_wait_for_retry_time(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    definition = ImportDealsWithSteps()
    usage_guard = ReservingUsageGuard(NotNow(retry_at=RETRY_AT, reason="low-budget"))

    async def run_and_read():
        with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
            run = await run_once(
                engine,
                definition,
                usage_guard=usage_guard,
                tenant="acme",
                procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN,
                saved_state={"next_page": 5},
                finished_iterations_count=4,
                # Both limits are 5, so a count that went up would end it.
                temporary_errors_count=4,
                runs_without_progress_count=4,
            )
        return (
            run.job_id,
            run.record,
            run.entries,
            await read_rows_of(engine, permits),
            await read_rows_of(engine, wake_ups),
            await read_procrastinate_jobs(engine),
        )

    job_id, record, [entry], permit_rows, wake_up_rows, [wake_up_job] = asyncio.run(run_and_read())

    assert definition.received_states == []
    assert [type(operation) for operation in usage_guard.operations] == [ReserveOperation]
    assert (record["status"], record["pending_reason"]) == ("pending", "usage-guard")
    assert record["usage_guard_reason"] == "low-budget"
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 5}, 4)
    assert (record["temporary_errors_count"], record["runs_without_progress_count"]) == (4, 4)
    assert record["last_error_kind"] is None
    assert entry["due_at"] == RETRY_AT
    assert permit_rows == []
    assert wake_up_rows == [{"tenant": "acme", "due_at": RETRY_AT, "procrastinate_job_id": wake_up_job["id"]}]
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.INFO,
            (
                f"The submitted job {job_id} of `import-deals-with-steps` for the tenant acme yielded, since the usage"
                ' guard said "not now" with the reason `low-budget`'
            ),
        )
    ]


@pytest.mark.main_case
def test_not_now_after_finished_job_iteration_saves_state_and_resets_count_of_runs(engine: AsyncEngine):
    usage_guard = ReservingUsageGuard()

    async def go_on_and_use_budget_up(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        usage_guard.reserve_answers.append(NotNow(retry_at=RETRY_AT, reason="low-budget"))
        return await go_on(state, context)

    run = asyncio.run(
        run_once(
            engine,
            ImportDealsWithSteps(go_on_and_use_budget_up),
            usage_guard=usage_guard,
            runs_without_progress_count=3,
        )
    )
    [entry] = run.entries

    assert (run.record["status"], run.record["pending_reason"]) == ("pending", "usage-guard")
    assert (run.record["saved_state"], run.record["finished_iterations_count"]) == ({"next_page": 2}, 1)
    assert run.record["runs_without_progress_count"] == 0
    assert entry["due_at"] == RETRY_AT


@pytest.mark.main_case
def test_usage_guard_is_called_while_no_transaction_is_open(engine: AsyncEngine, database_url: URL):
    async def run_with_one_connection():
        # The usage guard would wait for the only connection and fail, if the loop still held it.
        small_engine = create_async_engine(database_url, pool_size=1, max_overflow=0, pool_timeout=1)

        async def use_connection() -> None:
            async with small_engine.connect() as connection:
                await connection.execute(select(1))

        usage_guard = ReservingUsageGuard(before_answer=use_connection)
        try:
            await run_once(small_engine, ImportDealsWithSteps(call_and_finish), usage_guard=usage_guard)
        finally:
            await small_engine.dispose()
        return usage_guard.operations, await read_rows_of(engine, job_records)

    operations, [record] = asyncio.run(run_with_one_connection())

    assert record["status"] == "succeeded"
    assert record["last_error_kind"] is None
    last_operation = operations[-1]
    assert isinstance(last_operation, SettleOperation)
    assert last_operation.calls == (FINISHED_CALL,)


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("definition_class", "step", "expected_operations"),
    [
        # The class of each operation, and the calls that the usage guard was told of
        pytest.param(ImportDealsWithSteps, wait_for_cancellation, [(SettleOperation, None)], id="settle-without-call"),
        pytest.param(
            ImportDealsWithSteps,
            wait_in_call,
            [(SettleOperation, (RecordedCall(operation_code="crm.deals_page", has_unknown_result=True),))],
            id="settle-with-open-call",
        ),
        pytest.param(ImportWithSteps, call_and_wait, [(ReportOperation, (FINISHED_CALL,))], id="report"),
    ],
)
def test_usage_guard_hears_of_calls_of_aborted_job_iteration(
    engine: AsyncEngine,
    definition_class: type[ImportWithSteps],
    step: Step,
    expected_operations: list[tuple[type[UsageGuardOperation], tuple[RecordedCall, ...] | None]],
):
    usage_guard = ReservingUsageGuard()

    async def cancel_during_job_iteration():
        job_iteration_started = asyncio.Event()

        async def signal_start_and_run_step(
            state: ImportState, context: JobIterationContext[ImportInput]
        ) -> IterationResult[ImportState]:
            job_iteration_started.set()
            return await step(state, context)

        run_task = asyncio.create_task(
            run_once(engine, definition_class(signal_start_and_run_step), usage_guard=usage_guard)
        )
        await job_iteration_started.wait()
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task
        return await read_rows_of(engine, job_records), await read_rows_of(engine, waiting_entries)

    [record], entries = asyncio.run(cancel_during_job_iteration())

    assert [
        (type(operation), operation.calls)
        for operation in usage_guard.operations
        if not isinstance(operation, ReserveOperation)
    ] == expected_operations
    assert (record["status"], record["external_calls_count"], entries) == ("running", 0, [])


# ---- Side cases ----


@pytest.mark.side_case
def test_call_that_is_open_when_job_iteration_is_cut_is_settled_with_temporary_error(engine: AsyncEngine):
    usage_guard = ReservingUsageGuard()

    asyncio.run(
        run_once(
            engine,
            ImportDealsWithSteps(wait_in_call),
            settings=ONE_SECOND_TIMEOUT_SETTINGS,
            usage_guard=usage_guard,
        )
    )

    [_, operation] = usage_guard.operations
    assert isinstance(operation, SettleOperation)
    assert operation.reservation == ReservingUsageGuard.DEFAULT_RESERVATION
    assert operation.calls is not None
    [call] = operation.calls
    assert (call.operation_code, call.has_unknown_result) == ("crm.deals_page", False)
    assert isinstance(call.error, TemporaryError)
    assert call.error.outcome is CallOutcome.UNKNOWN


@pytest.mark.side_case
def test_job_iteration_without_usage_items_and_calls_leaves_usage_guard_alone(engine: AsyncEngine):
    usage_guard = ReservingUsageGuard()

    asyncio.run(run_once(engine, ImportWithSteps(finish), usage_guard=usage_guard))

    assert usage_guard.operations == []


@pytest.mark.side_case
def test_error_of_usage_items_is_unexpected_error(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    usage_guard = ReservingUsageGuard()

    with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
        record = asyncio.run(
            run_once(
                engine,
                ImportWithFailingUsageItems(),
                usage_guard=usage_guard,
                procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN,
            )
        ).record

    assert usage_guard.operations == []
    assert (record["status"], record["pending_reason"]) == ("pending", "retry-time")
    assert (record["last_error_kind"], record["temporary_errors_count"]) == ("unexpected", 1)
    [log_record] = caplog.records
    assert log_record.exc_info is not None
    assert str(log_record.exc_info[1]) == "the usage items failed"


@pytest.mark.side_case
def test_not_now_with_unstorable_state_is_unexpected_error(engine: AsyncEngine):
    usage_guard = ReservingUsageGuard()

    async def return_unstorable_state(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        usage_guard.reserve_answers.append(NotNow(retry_at=RETRY_AT, reason="low-budget"))
        return Continue(UNSTORABLE_STATE)

    # The usual count would already fail on the unstorable state, before the usage guard is asked.
    class ImportWithFixedUsageItems(ImportDealsWithSteps):
        @override
        def get_iteration_usage_items(self, state: ImportState, job_input: ImportInput) -> Sequence[UsageItem]:
            return [UsageItem(operation_code="crm.deals_page", count=1)]

    record = asyncio.run(
        run_once(
            engine,
            ImportWithFixedUsageItems(return_unstorable_state),
            usage_guard=usage_guard,
            saved_state={"next_page": 1},
        )
    ).record

    assert (record["status"], record["pending_reason"]) == ("pending", "retry-time")
    assert (record["last_error_kind"], record["temporary_errors_count"]) == ("unexpected", 1)
    assert record["runs_without_progress_count"] == 1
    assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 1}, 0)


# The usage guard would otherwise not hear of the calls that were made.
@pytest.mark.side_case
def test_second_cancellation_does_not_cut_settle(engine: AsyncEngine):
    async def cancel_twice():
        settle_started = asyncio.Event()
        may_settle_end = asyncio.Event()

        async def call_and_finish_before_held_answer(
            state: ImportState, context: JobIterationContext[ImportInput]
        ) -> IterationResult[ImportState]:
            # From here on, the usage guard is only told of the calls.
            usage_guard.before_answer = wait_for_test
            return await call_and_finish(state, context)

        async def wait_for_test() -> None:
            settle_started.set()
            await may_settle_end.wait()

        usage_guard = ReservingUsageGuard()
        run_task = asyncio.create_task(
            run_once(engine, ImportDealsWithSteps(call_and_finish_before_held_answer), usage_guard=usage_guard)
        )
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await settle_started.wait()
            for _ in range(2):
                run_task.cancel()
                # The cancellation reaches the run before the next one.
                await asyncio.sleep(0)
            may_settle_end.set()
            with pytest.raises(asyncio.CancelledError):
                await run_task
        return usage_guard.operations, await read_rows_of(engine, job_records)

    operations, [record] = asyncio.run(cancel_twice())

    last_operation = operations[-1]
    assert isinstance(last_operation, SettleOperation)
    assert last_operation.calls == (FINISHED_CALL,)
    assert record["status"] == "running"


# A worker that stops would otherwise wait for the usage guard.
@pytest.mark.side_case
def test_settle_that_does_not_end_after_cancellation_is_cut(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(JobIterationRunner, "USAGE_GUARD_TIME_AFTER_CANCELLATION_S", 0)

    async def cancel_during_settle():
        settle_started = asyncio.Event()
        settle_cut = asyncio.Event()

        async def note_start_and_wait_for_cut() -> None:
            settle_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                settle_cut.set()

        async def finish_before_long_settle(
            state: ImportState, context: JobIterationContext[ImportInput]
        ) -> IterationResult[ImportState]:
            usage_guard.before_answer = note_start_and_wait_for_cut
            return await finish(state, context)

        usage_guard = ReservingUsageGuard()
        job_id = await insert_dispatched_job(
            engine, procrastinate_job_id=7, job_definition_name="import-deals-with-steps", tenant="acme"
        )
        run_task = asyncio.create_task(
            make_job_runner(
                engine,
                ImportDealsWithSteps(finish_before_long_settle),
                settings=RETRY_SETTINGS,
                usage_guard=usage_guard,
            ).run(job_id, procrastinate_job_id=7, should_stop=should_stop_by_default)
        )
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await settle_started.wait()
            run_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run_task
            await settle_cut.wait()
        return job_id

    job_id = asyncio.run(cancel_during_settle())

    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.ERROR,
            (
                f"The usage guard did not end `settle` in time after a cancellation, for the submitted job {job_id} of"
                " `import-deals-with-steps` for the tenant acme"
            ),
        )
    ]


@pytest.mark.side_case
@pytest.mark.parametrize(
    "late_error",
    [pytest.param(ConnectionError("its store is away"), id="error"), pytest.param(None, id="answer")],
)
def test_error_of_settle_that_ends_after_its_cut_is_logged(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    late_error: Exception | None,
):
    monkeypatch.setattr(JobIterationRunner, "USAGE_GUARD_TIME_AFTER_CANCELLATION_S", 0)

    async def cancel_during_settle():
        settle_started = asyncio.Event()
        may_settle_end = asyncio.Event()

        async def swallow_cut_and_wait_for_test() -> None:
            settle_started.set()
            await swallow_cancellation_in_host_code()
            await may_settle_end.wait()

        async def finish_before_long_settle(
            state: ImportState, context: JobIterationContext[ImportInput]
        ) -> IterationResult[ImportState]:
            usage_guard.before_answer = swallow_cut_and_wait_for_test
            return await finish(state, context)

        usage_guard = ReservingUsageGuard(settle_or_report_error=late_error)
        job_id = await insert_dispatched_job(
            engine, procrastinate_job_id=7, job_definition_name="import-deals-with-steps", tenant="acme"
        )
        run_task = asyncio.create_task(
            make_job_runner(
                engine,
                ImportDealsWithSteps(finish_before_long_settle),
                settings=RETRY_SETTINGS,
                usage_guard=usage_guard,
            ).run(job_id, procrastinate_job_id=7, should_stop=should_stop_by_default)
        )
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await settle_started.wait()
            run_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run_task
            may_settle_end.set()
            while asyncio.all_tasks() != {asyncio.current_task()}:
                await asyncio.sleep(POLL_INTERVAL_S)
        return job_id

    job_id = asyncio.run(cancel_during_settle())

    # The first line is the one of the cut.
    late_log_records = caplog.records[1:]
    assert [
        (log_record.name, log_record.levelno, log_record.getMessage(), log_record.exc_info and log_record.exc_info[1])
        for log_record in late_log_records
    ] == (
        []
        if late_error is None
        else [
            (
                "procrastinate_iteration",
                logging.ERROR,
                (
                    f"The usage guard failed in `settle` after the call was cut, for the submitted job {job_id} of"
                    " `import-deals-with-steps` for the tenant acme"
                ),
                late_error,
            )
        ]
    )


@pytest.mark.side_case
def test_cancellation_during_reserve_runs_no_job_iteration(engine: AsyncEngine):
    async def cancel_during_reserve():
        reserve_started = asyncio.Event()

        async def wait_in_reserve() -> None:
            reserve_started.set()
            await asyncio.Event().wait()

        definition = ImportDealsWithSteps()
        run_task = asyncio.create_task(
            run_once(engine, definition, usage_guard=ReservingUsageGuard(before_answer=wait_in_reserve))
        )
        await reserve_started.wait()
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task
        return definition.received_states, await read_rows_of(engine, job_records)

    received_states, [record] = asyncio.run(cancel_during_reserve())

    assert received_states == []
    assert record["status"] == "running"


# The reserved budget would otherwise stay taken, although no call was made.
@pytest.mark.side_case
def test_reservation_that_comes_after_cancellation_is_settled_without_calls(engine: AsyncEngine):
    async def cancel_during_reserve():
        reserve_started = asyncio.Event()

        async def swallow_cancellation_in_reserve() -> None:
            usage_guard.before_answer = None
            reserve_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass

        usage_guard = ReservingUsageGuard(before_answer=swallow_cancellation_in_reserve)
        definition = ImportDealsWithSteps()
        run_task = asyncio.create_task(run_once(engine, definition, usage_guard=usage_guard))
        await reserve_started.wait()
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task
        return definition.received_states, usage_guard.operations, await read_rows_of(engine, job_records)

    received_states, operations, [record] = asyncio.run(cancel_during_reserve())

    assert received_states == []
    assert operations[1:] == [SettleOperation(reservation=ReservingUsageGuard.DEFAULT_RESERVATION, calls=())]
    assert record["status"] == "running"
