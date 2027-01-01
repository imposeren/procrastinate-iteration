"""Tests of the loop of job iterations: its course, its checkpoints, its counters and its log lines.

Docs: architecture/jobs/loop.md
Docs: architecture/jobs/releases.md#the-saved-states-version
Docs: architecture/jobs/observability.md#progress
Docs: architecture/jobs/observability.md#logs
"""

import asyncio
import logging
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import RowMapping
from sqlalchemy.ext.asyncio import AsyncEngine
from typing_extensions import override

from crm_jobs import (
    ImportInput,
    ImportState,
    ImportWithSteps,
    Step,
    finish,
    go_on,
    make_failing_step,
    swallow_cancellation,
    turn_cancellation_into_error,
    wait_for_cancellation,
)
from database_rows import (
    UNUSED_PROCRASTINATE_JOB_ID,
    insert_dispatched_job,
    insert_job_record,
    insert_permit,
    read_database_time,
    read_rows_of,
)
from job_runs import JOBS_COUNT_AFTER_FIRST_RUN, make_job_runner, should_stop_by_default
from procrastinate_iteration._internal.compat import uuid7
from procrastinate_iteration._internal.dispatch.dispatcher import Dispatcher
from procrastinate_iteration._internal.loop import loop
from procrastinate_iteration._internal.storage.tables import job_records, permits, waiting_entries, wake_ups
from procrastinate_iteration.definitions import Continue, Finish, IterationResult, JobIterationContext
from procrastinate_iteration.errors import CallOutcome, TemporaryError
from procrastinate_iteration.job_context import RunningJobContext, get_running_job_context
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.submitted_jobs import DoneWork
from times import FakeClock


class ImportWithDoneWork(ImportWithSteps):
    @override
    def get_done_work(self, state: ImportState, job_input: ImportInput) -> DoneWork | None:
        return DoneWork(done_count=state.next_page - 1, total_count=job_input.page_count)


class RecordReadingSteps:
    """Job iterations that go on, each of which first notes the job record as another transaction sees it."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.records: list[RowMapping] = []

    async def go_on(
        self, state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        self.records.extend(await read_rows_of(self.engine, job_records))
        return await go_on(state, context)


async def record_two_calls(
    state: ImportState, context: JobIterationContext[ImportInput]
) -> IterationResult[ImportState]:
    for operation_code in ("crm.token", "crm.contacts_page"):
        with context.call_recorder.record(operation_code):
            pass
    return await go_on(state, context)


async def fail_in_call(state: ImportState, context: JobIterationContext[ImportInput]) -> IterationResult[ImportState]:
    with context.call_recorder.record("crm.contacts_page"):
        raise TemporaryError(outcome=CallOutcome.UNKNOWN)


# ---- Main cases ----


@pytest.mark.main_case
def test_run_goes_from_first_to_last_job_iteration(engine: AsyncEngine):
    async def finish_with_reason(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        return Finish(
            state.model_copy(update={"next_page": 4}), reason="all-imported", details={"skipped": ["a", 1, None]}
        )

    definition = ImportWithDoneWork(go_on, go_on, finish_with_reason)

    async def run_and_read():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7, job_input={"page_count": 3})
        started_at = await read_database_time(engine)
        await make_job_runner(engine, definition).run(
            job_id, procrastinate_job_id=7, should_stop=should_stop_by_default
        )
        return (
            started_at,
            await read_rows_of(engine, job_records),
            await read_rows_of(engine, permits),
            await read_rows_of(engine, waiting_entries),
        )

    started_at, [record], permit_rows, entry_rows = asyncio.run(run_and_read())

    assert [state.next_page for state in definition.received_states] == [1, 2, 3]
    assert (record["status"], record["end_cause"], record["pending_reason"]) == ("succeeded", "finished", None)
    assert (record["end_reason"], record["end_details"]) == ("all-imported", {"skipped": ["a", 1, None]})
    assert record["saved_state"] == {"next_page": 4}
    assert (record["finished_iterations_count"], record["procrastinate_jobs_count"]) == (3, 1)
    assert (record["done_count"], record["total_count"]) == (3, 3)
    assert record["last_checkpoint_at"] > started_at
    assert (record["last_error_kind"], record["runs_without_progress_count"]) == (None, 0)
    assert (permit_rows, entry_rows) == ([], [])


@pytest.mark.main_case
def test_continuation_starts_behind_last_finished_job_iteration(engine: AsyncEngine):
    definition = ImportWithSteps(go_on, go_on, make_failing_step(TemporaryError(outcome=CallOutcome.NO_EFFECT)), finish)
    # The dispatcher that runs after the yield finds the entry due.
    settings = JobSchedulerSettings(
        job_retry_first_delay_seconds=0, job_retry_max_delay_seconds=0, job_retry_max_jitter_seconds=0
    )

    async def run_twice():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=UNUSED_PROCRASTINATE_JOB_ID, fencing_token=1)
        job_runner = make_job_runner(engine, definition, settings=settings)
        await job_runner.run(
            job_id, procrastinate_job_id=UNUSED_PROCRASTINATE_JOB_ID, should_stop=should_stop_by_default
        )
        [permit] = await read_rows_of(engine, permits)
        await job_runner.run(
            job_id, procrastinate_job_id=permit["procrastinate_job_id"], should_stop=should_stop_by_default
        )
        return permit, await read_rows_of(engine, job_records)

    permit, [record] = asyncio.run(run_twice())

    assert [state.next_page for state in definition.received_states] == [1, 2, 3, 3]
    assert permit["fencing_token"] == 2
    assert record["status"] == "succeeded"
    assert record["saved_state"] == {"next_page": 4}
    assert (record["finished_iterations_count"], record["procrastinate_jobs_count"]) == (3, 2)


@pytest.mark.main_case
def test_checkpoint_comes_after_number_of_job_iterations(engine: AsyncEngine):
    steps = RecordReadingSteps(engine)
    definition = ImportWithDoneWork(steps.go_on, steps.go_on, steps.go_on, finish)

    async def run_import():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7, runs_without_progress_count=2)
        await make_job_runner(
            engine, definition, settings=JobSchedulerSettings(job_checkpoint_iterations=2, job_checkpoint_seconds=3600)
        ).run(job_id, procrastinate_job_id=7, should_stop=should_stop_by_default)

    asyncio.run(run_import())

    # The status, the next page of the saved state, the counts of finished job iterations, of done work and of runs
    # without progress, and whether there was a checkpoint
    assert [
        (
            record["status"],
            record["saved_state"]["next_page"],
            record["finished_iterations_count"],
            record["done_count"],
            record["runs_without_progress_count"],
            record["last_checkpoint_at"] is not None,
        )
        for record in steps.records
    ] == [("running", 1, 0, None, 2, False), ("running", 1, 0, None, 2, False), ("running", 3, 2, 2, 0, True)]


@pytest.mark.main_case
def test_checkpoint_comes_after_time_and_adds_running_time(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch):
    clock = FakeClock()
    monkeypatch.setattr(loop, "monotonic", clock)
    steps = RecordReadingSteps(engine)

    async def take_three_seconds(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        clock.now_s += 3
        return await steps.go_on(state, context)

    async def take_one_second_and_finish(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        clock.now_s += 1
        return await finish(state, context)

    # The second job iteration ends exactly at the time of the checkpoint.
    definition = ImportWithSteps(*[take_three_seconds] * 3, take_one_second_and_finish)

    async def run_and_read():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7, running_time_seconds=100)
        await make_job_runner(
            engine, definition, settings=JobSchedulerSettings(job_checkpoint_iterations=100, job_checkpoint_seconds=6)
        ).run(job_id, procrastinate_job_id=7, should_stop=should_stop_by_default)
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(run_and_read())

    assert [record["running_time_seconds"] for record in steps.records] == [100, 100, 106]
    assert record["running_time_seconds"] == 110


@pytest.mark.main_case
def test_unknown_field_of_newer_release_is_kept(engine: AsyncEngine):
    async def run_and_read():
        job_id = await insert_dispatched_job(
            engine, procrastinate_job_id=7, saved_state={"next_page": 1, "cursor": "from-newer-release"}
        )
        await make_job_runner(
            engine, ImportWithSteps(go_on, finish), settings=JobSchedulerSettings(job_checkpoint_iterations=1)
        ).run(job_id, procrastinate_job_id=7, should_stop=should_stop_by_default)
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(run_and_read())

    assert record["saved_state"] == {"next_page": 3, "cursor": "from-newer-release"}


@pytest.mark.main_case
def test_stop_makes_loop_yield_after_its_job_iteration(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    definition = ImportWithDoneWork(go_on)
    dispatcher = AsyncMock(spec=Dispatcher)

    async def run_and_read():
        job_id = await insert_dispatched_job(
            engine,
            procrastinate_job_id=7,
            tenant="acme",
            kind="latency-sensitive",
            runs_without_progress_count=2,
            procrastinate_jobs_count=JOBS_COUNT_AFTER_FIRST_RUN,
        )
        with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
            await make_job_runner(engine, definition, dispatcher=dispatcher).run(
                job_id, procrastinate_job_id=7, should_stop=lambda: True
            )
        return (
            job_id,
            await read_rows_of(engine, job_records),
            await read_rows_of(engine, waiting_entries),
            await read_rows_of(engine, permits),
            await read_rows_of(engine, wake_ups),
        )

    job_id, [record], [entry], permit_rows, wake_up_rows = asyncio.run(run_and_read())

    assert (record["status"], record["pending_reason"]) == ("pending", None)
    assert record["saved_state"] == {"next_page": 2}
    assert (record["finished_iterations_count"], record["done_count"]) == (1, 1)
    assert record["runs_without_progress_count"] == 0
    assert (entry["job_id"], entry["tenant"], entry["kind"]) == (job_id, "acme", "latency-sensitive")
    assert entry["due_at"] == entry["entered_at"]
    assert (permit_rows, wake_up_rows) == ([], [])
    dispatcher.run_and_log_error.assert_awaited_once_with("acme", occasion="yield")
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.INFO,
            (
                f"The submitted job {job_id} of `import-with-steps` for the tenant acme yielded, since its worker is"
                " told to stop"
            ),
        )
    ]


@pytest.mark.main_case
def test_stop_does_not_matter_after_last_job_iteration(engine: AsyncEngine):
    async def run_and_read():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7)
        await make_job_runner(engine, ImportWithSteps(finish)).run(
            job_id, procrastinate_job_id=7, should_stop=lambda: True
        )
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(run_and_read())

    assert record["status"] == "succeeded"


@pytest.mark.main_case
def test_state_of_other_version_ends_submitted_job(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    definition = ImportWithSteps()

    async def run_and_read():
        job_id = await insert_dispatched_job(
            engine,
            procrastinate_job_id=7,
            tenant="acme",
            state_version=2,
            saved_state={"next_page": 1},
            external_calls_count=5,
            procrastinate_jobs_count=3,
        )
        with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
            await make_job_runner(engine, definition).run(
                job_id, procrastinate_job_id=7, should_stop=should_stop_by_default
            )
        return job_id, await read_rows_of(engine, job_records), await read_rows_of(engine, permits)

    job_id, [record], permit_rows = asyncio.run(run_and_read())

    assert (record["status"], record["pending_reason"]) == ("failed", None)
    assert (record["end_cause"], record["end_saved_state_version"]) == ("saved-state-version", 2)
    assert record["procrastinate_jobs_count"] == 4
    assert record["saved_state"] == {"next_page": 1}
    assert permit_rows == []
    assert definition.received_states == []
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.ERROR,
            (
                f"The submitted job {job_id} of `import-with-steps` for the tenant acme ended as failed after 5 calls"
                " to external services, since its saved state has a version that this process cannot read. The end"
                " cause: saved-state-version (2)"
            ),
        )
    ]


@pytest.mark.main_case
def test_unknown_job_definition_changes_nothing(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def run_and_read():
        job_id = await insert_dispatched_job(
            engine, procrastinate_job_id=7, tenant="acme", job_definition_name="import-from-newer-release"
        )
        rows_before = await read_rows_of(engine, job_records), await read_rows_of(engine, permits)
        await make_job_runner(engine).run(job_id, procrastinate_job_id=7, should_stop=should_stop_by_default)
        return job_id, rows_before, (await read_rows_of(engine, job_records), await read_rows_of(engine, permits))

    job_id, rows_before, rows_after = asyncio.run(run_and_read())

    assert rows_after == rows_before
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.WARNING,
            (
                f"The submitted job {job_id} for the tenant acme does not run here, since this process does not know"
                " its job definition `import-from-newer-release`"
            ),
        )
    ]


@pytest.mark.main_case
@pytest.mark.parametrize(
    "has_job_record",
    [
        pytest.param(True, id="with-job-record"),
        # The host app has deleted the submitted job meanwhile.
        pytest.param(False, id="without-job-record"),
    ],
)
def test_procrastinate_job_without_permit_changes_nothing(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, has_job_record: bool
):
    definition = ImportWithSteps()

    async def run_and_read():
        job_id = await insert_job_record(engine, job_definition_name="import-with-steps") if has_job_record else uuid7()
        other_job_id = await insert_job_record(engine, job_definition_name="import-with-steps")
        # The Procrastinate job has a permit, but for another submitted job.
        await insert_permit(engine, other_job_id, procrastinate_job_id=7)
        rows_before = await read_rows_of(engine, job_records), await read_rows_of(engine, permits)
        with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
            await make_job_runner(engine, definition).run(
                job_id, procrastinate_job_id=7, should_stop=should_stop_by_default
            )
        return job_id, rows_before, (await read_rows_of(engine, job_records), await read_rows_of(engine, permits))

    job_id, rows_before, rows_after = asyncio.run(run_and_read())

    assert rows_after == rows_before
    assert definition.received_states == []
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.INFO,
            (
                "The Procrastinate job 7 ends without doing anything, since it has no permit for the submitted job"
                f" {job_id}"
            ),
        )
    ]


@pytest.mark.main_case
@pytest.mark.parametrize(
    "cancelled_step",
    [
        pytest.param(wait_for_cancellation, id="lets-cancellation-through"),
        pytest.param(swallow_cancellation, id="returns-result"),
        pytest.param(turn_cancellation_into_error, id="raises-other-error"),
    ],
)
def test_cancellation_from_outside_passes_through_and_writes_nothing(engine: AsyncEngine, cancelled_step: Step):
    async def cancel_during_job_iteration():
        job_iteration_started = asyncio.Event()

        async def start_step(
            state: ImportState, context: JobIterationContext[ImportInput]
        ) -> IterationResult[ImportState]:
            job_iteration_started.set()
            return await cancelled_step(state, context)

        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7)
        run_task = asyncio.create_task(
            make_job_runner(engine, ImportWithSteps(start_step)).run(
                job_id, procrastinate_job_id=7, should_stop=should_stop_by_default
            )
        )
        await job_iteration_started.wait()
        rows_before = await read_rows_of(engine, job_records), await read_rows_of(engine, permits)
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task
        return rows_before, (await read_rows_of(engine, job_records), await read_rows_of(engine, permits))

    rows_before, rows_after = asyncio.run(cancel_during_job_iteration())

    assert rows_after == rows_before
    [record], _ = rows_after
    assert record["status"] == "running"


# ---- Side cases ----


# A value of a wrong type would otherwise show only after a restart, when the state is read from the database.
@pytest.mark.side_case
def test_loop_goes_on_with_state_as_it_is_read_back(engine: AsyncEngine):
    async def return_number_as_text(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        return Continue(state.model_copy(update={"next_page": "2"}))

    definition = ImportWithSteps(return_number_as_text, finish)

    async def run_import():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7)
        await make_job_runner(engine, definition, settings=JobSchedulerSettings(job_checkpoint_iterations=1)).run(
            job_id, procrastinate_job_id=7, should_stop=should_stop_by_default
        )

    asyncio.run(run_import())

    assert [state.next_page for state in definition.received_states] == [1, 2]


@pytest.mark.side_case
def test_calls_of_failed_job_iteration_are_counted_too(engine: AsyncEngine):
    async def run_and_read():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7, external_calls_count=10)
        await make_job_runner(engine, ImportWithSteps(record_two_calls, fail_in_call)).run(
            job_id, procrastinate_job_id=7, should_stop=should_stop_by_default
        )
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(run_and_read())

    assert record["external_calls_count"] == 13


@pytest.mark.side_case
def test_start_is_logged_once_and_ending_with_its_calls(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    definition = ImportWithSteps(go_on, record_two_calls, finish)

    async def run_twice():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=UNUSED_PROCRASTINATE_JOB_ID, tenant="acme")
        job_runner = make_job_runner(engine, definition)
        with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
            await job_runner.run(job_id, procrastinate_job_id=UNUSED_PROCRASTINATE_JOB_ID, should_stop=lambda: True)
            [permit] = await read_rows_of(engine, permits)
            await job_runner.run(
                job_id, procrastinate_job_id=permit["procrastinate_job_id"], should_stop=should_stop_by_default
            )
        return job_id

    job_id = asyncio.run(run_twice())

    job_description = f"The submitted job {job_id} of `import-with-steps` for the tenant acme"
    assert caplog.record_tuples == [
        ("procrastinate_iteration", logging.INFO, f"{job_description} started"),
        ("procrastinate_iteration", logging.INFO, f"{job_description} yielded, since its worker is told to stop"),
        ("procrastinate_iteration", logging.INFO, f"{job_description} now waits for: worker-slot"),
        (
            "procrastinate_iteration",
            logging.INFO,
            f"{job_description} ended as succeeded after 2 calls to external services, with the end cause: finished",
        ),
    ]


@pytest.mark.side_case
def test_log_lines_of_run_carry_context_of_running_job(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    host_app_logger = logging.getLogger("crm")
    # The message of each line, with the context that a host app's filter would add to it
    noted_lines: list[tuple[str, RunningJobContext | None]] = []

    def note_context(log_record: logging.LogRecord) -> bool:
        noted_lines.append((log_record.getMessage(), get_running_job_context()))
        return True

    async def log_and_finish(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        host_app_logger.info("Imported a page")
        return await finish(state, context)

    async def run_import():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7, tenant="acme", request_id="request-1")
        await make_job_runner(engine, ImportWithSteps(log_and_finish)).run(
            job_id, procrastinate_job_id=7, should_stop=should_stop_by_default
        )
        return job_id, get_running_job_context()

    caplog.handler.addFilter(note_context)
    try:
        with (
            caplog.at_level(logging.INFO, logger="procrastinate_iteration"),
            caplog.at_level(logging.INFO, logger="crm"),
        ):
            job_id, context_afterwards = asyncio.run(run_import())
    finally:
        caplog.handler.removeFilter(note_context)

    running_job_context = RunningJobContext(
        tenant="acme", job_id=job_id, job_definition_name="import-with-steps", request_id="request-1"
    )
    [start_line, host_app_line, end_line] = noted_lines
    assert host_app_line == ("Imported a page", running_job_context)
    assert (start_line[1], end_line[1]) == (running_job_context, running_job_context)
    assert context_afterwards is None


@pytest.mark.side_case
def test_run_in_task_that_was_cancelled_before_goes_on(engine: AsyncEngine):
    async def run_after_cancellation(job_id: UUID) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await make_job_runner(engine, ImportWithSteps(go_on, finish)).run(
                job_id, procrastinate_job_id=7, should_stop=should_stop_by_default
            )

    async def cancel_and_read():
        run_task = asyncio.create_task(
            run_after_cancellation(await insert_dispatched_job(engine, procrastinate_job_id=7))
        )
        # The task waits before it is cancelled.
        await asyncio.sleep(0)
        run_task.cancel()
        await run_task
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(cancel_and_read())

    assert record["status"] == "succeeded"


@pytest.mark.side_case
def test_cancellation_that_was_taken_back_does_not_count(engine: AsyncEngine):
    async def cancel_and_take_back(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        current_task = asyncio.current_task()
        assert current_task is not None
        current_task.cancel()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            current_task.uncancel()
        return await finish(state, context)

    async def run_and_read():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7)
        await make_job_runner(engine, ImportWithSteps(cancel_and_take_back)).run(
            job_id, procrastinate_job_id=7, should_stop=should_stop_by_default
        )
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(run_and_read())

    assert record["status"] == "succeeded"


# The log lines about other submitted jobs would otherwise carry the context of this one.
@pytest.mark.side_case
def test_dispatch_after_yield_has_no_context_of_running_job(engine: AsyncEngine):
    dispatcher = AsyncMock(spec=Dispatcher)
    contexts_of_dispatches: list[RunningJobContext | None] = []

    async def note_context(tenant: str, **options: object) -> None:
        contexts_of_dispatches.append(get_running_job_context())

    dispatcher.run_and_log_error.side_effect = note_context

    async def yield_after_stop():
        job_id = await insert_dispatched_job(engine, procrastinate_job_id=7)
        await make_job_runner(engine, ImportWithSteps(go_on), dispatcher=dispatcher).run(
            job_id, procrastinate_job_id=7, should_stop=lambda: True
        )

    asyncio.run(yield_after_stop())

    assert contexts_of_dispatches == [None]
