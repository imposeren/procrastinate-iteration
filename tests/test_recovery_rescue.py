"""Tests of the rescue, by which the recovery task handles the Procrastinate jobs that a killed worker leaves.

Docs: architecture/jobs/recovery.md#stalled-procrastinate-jobs
Docs: architecture/jobs/retries-and-limits.md#limits-on-a-submitted-job
Docs: architecture/jobs/locks.md#holder-and-fencing-token
Docs: behavior/jobs.md#after-a-crash
"""

import asyncio
import logging
from collections.abc import Sequence
from datetime import timedelta
from unittest.mock import AsyncMock

import psycopg
import pytest
from procrastinate.exceptions import ConnectorException
from procrastinate.jobs import Status
from procrastinate.manager import JobManager
from sqlalchemy import RowMapping, delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from crm_jobs import ImportContacts, ImportInput, ImportState, ImportWithSteps, finish, go_on
from database_rows import (
    insert_job_record,
    insert_job_with_run,
    insert_procrastinate_job,
    insert_waiting_job,
    read_database_time,
    read_procrastinate_jobs,
    read_rows_of,
    read_rows_of_tables,
    set_procrastinate_status,
    wait_for_waiting_lock,
)
from job_runs import EACH_TIME_CHECKPOINT_SETTINGS, make_job_runner, run_recovery, should_stop_by_default
from log_lines import get_package_log_lines
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter
from procrastinate_iteration._internal.recovery.recovery_writes import RecoveryWriter
from procrastinate_iteration._internal.storage.tables import job_records, permits, waiting_entries
from procrastinate_iteration.definitions import IterationResult, JobIterationContext
from procrastinate_iteration.settings import JobSchedulerSettings

pytestmark = pytest.mark.usefixtures("log_debug_lines")


async def read_procrastinate_statuses(engine: AsyncEngine) -> list[str]:
    """Return the statuses of Procrastinate's jobs, in the order in which they were deferred."""
    return [procrastinate_job["status"] for procrastinate_job in await read_procrastinate_jobs(engine)]


# ---- Main cases ----


@pytest.mark.main_case
def test_submitted_job_of_killed_worker_gets_new_procrastinate_job(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
):
    async def rescue_and_read():
        job_id, _ = await insert_job_with_run(
            engine,
            job_definition_name="import-with-steps",
            tenant="acme",
            kind="latency-sensitive",
            queue="imports",
            fencing_token=4,
            rescues_count=1,
            temporary_errors_count=2,
            runs_without_progress_count=3,
            procrastinate_jobs_count=5,
            running_time_seconds=6,
            saved_state={"next_page": 7},
        )
        [record_before] = await read_rows_of(engine, job_records)
        # Without the job definition, which a rescue does not need
        await run_recovery(engine)
        return (
            job_id,
            record_before,
            await read_rows_of(engine, job_records),
            await read_rows_of(engine, permits),
            await read_procrastinate_jobs(engine),
        )

    job_id, record_before, [record], permit_rows, [old_job, new_job] = asyncio.run(rescue_and_read())

    assert record == dict(record_before) | {
        "status": "pending",
        "pending_reason": "worker-slot",
        "fencing_token": 5,
        "rescues_count": 2,
    }
    assert permit_rows == [
        {
            "job_id": job_id,
            "tenant": "acme",
            "kind": "latency-sensitive",
            "procrastinate_job_id": new_job["id"],
            "fencing_token": 5,
        }
    ]
    assert old_job["status"] == "failed"
    assert (new_job["status"], new_job["queue_name"], new_job["priority"]) == ("todo", "imports", 20)
    assert new_job["args"] == {"job_id": str(job_id)}
    assert get_package_log_lines(caplog) == [
        (
            logging.WARNING,
            (
                f"The submitted job {job_id} of `import-with-steps` for the tenant acme goes on in a new Procrastinate"
                " job, since its worker was killed. Its rescues so far: 2"
            ),
        )
    ]


@pytest.mark.main_case
def test_run_of_live_worker_is_left_alone(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def recover_and_read():
        await insert_job_with_run(engine, heartbeat_age=timedelta(seconds=5))
        rows_before = await read_rows_of_tables(engine, job_records, permits)
        await run_recovery(engine)
        rows_after = await read_rows_of_tables(engine, job_records, permits)
        return rows_before, rows_after, await read_procrastinate_statuses(engine)

    rows_before, rows_after, statuses = asyncio.run(recover_and_read())

    assert rows_after == rows_before
    assert statuses == ["doing"]
    assert get_package_log_lines(caplog) == []


@pytest.mark.main_case
def test_rescue_at_limit_ends_submitted_job_with_its_last_error(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def rescue_and_read():
        job_id, _ = await insert_job_with_run(
            engine,
            job_definition_name="import-with-steps",
            tenant="acme",
            rescues_count=2,
            last_error_kind="temporary",
            last_error_outcome="unknown",
        )
        await run_recovery(engine, settings=JobSchedulerSettings(job_max_rescues=3, recovery_max_delay_seconds=0))
        return (
            job_id,
            await read_rows_of(engine, job_records),
            await read_rows_of(engine, permits),
            await read_procrastinate_statuses(engine),
        )

    job_id, [record], permit_rows, statuses = asyncio.run(rescue_and_read())

    assert (record["status"], record["end_cause"], record["end_limit_name"]) == ("failed", "limit", "rescues")
    assert (record["last_error_kind"], record["last_error_outcome"]) == ("temporary", "unknown")
    assert (record["rescues_count"], record["pending_reason"]) == (3, None)
    assert permit_rows == []
    assert statuses == ["failed"]
    assert get_package_log_lines(caplog) == [
        (
            logging.ERROR,
            (
                f"The submitted job {job_id} of `import-with-steps` for the tenant acme ended as failed after 0 calls"
                " to external services, since its workers were killed too often. The end cause: limit (rescues)"
            ),
        )
    ]


@pytest.mark.main_case
def test_stalled_run_without_permit_is_only_finished(engine: AsyncEngine):
    async def recover_and_read():
        # The worker died right after its yield had committed.
        await insert_job_with_run(engine, status="succeeded")
        async with engine.begin() as connection:
            await connection.execute(delete(permits))
        records_before = await read_rows_of(engine, job_records)
        await run_recovery(engine)
        return records_before, await read_rows_of(engine, job_records), await read_procrastinate_statuses(engine)

    records_before, records_after, statuses = asyncio.run(recover_and_read())

    assert records_after == records_before
    assert statuses == ["failed"]


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("task_name", "expected_status"),
    [
        pytest.param("procrastinate_iteration.wake_up", "failed", id="wake-up"),
        pytest.param("procrastinate_iteration.recover", "failed", id="recovery-tick"),
        pytest.param("host_app.send_letters", "doing", id="task-of-host-app"),
    ],
)
def test_stalled_job_without_submitted_job_is_finished_if_it_is_of_package(
    engine: AsyncEngine, task_name: str, expected_status: str
):
    async def recover_and_read():
        await insert_procrastinate_job(engine, task_name=task_name)
        await run_recovery(engine)
        return await read_procrastinate_statuses(engine)

    statuses = asyncio.run(recover_and_read())

    assert statuses == [expected_status]


@pytest.mark.main_case
def test_two_ticks_at_same_time_rescue_once(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def recover_twice_at_once():
        await insert_job_with_run(engine, fencing_token=1)
        # Both ticks and this test meet here once both ticks have read the same stalled Procrastinate job.
        after_read_barrier = asyncio.Barrier(3)

        async with AsyncSession(engine) as session:
            # Keeps either tick from repairing it before the other has read, and ends only when a tick waits for it
            await session.execute(text("LOCK TABLE procrastinate_iteration_job_records IN EXCLUSIVE MODE"))
            ticks = asyncio.gather(*(run_recovery(engine, after_read=after_read_barrier.wait) for _ in range(2)))
            await after_read_barrier.wait()
            await wait_for_waiting_lock(engine)
        await ticks
        return await read_rows_of(engine, job_records), await read_procrastinate_statuses(engine)

    [record], statuses = asyncio.run(recover_twice_at_once())

    assert (record["rescues_count"], record["fencing_token"]) == (1, 2)
    assert statuses == ["failed", "todo"]
    # The other tick may also find the job record locked, which gives a DEBUG line.
    assert [level for level, _ in get_package_log_lines(caplog) if level != logging.DEBUG] == [logging.WARNING]


@pytest.mark.main_case
def test_run_that_worker_finishes_after_read_is_left_alone(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def recover_and_read():
        _, procrastinate_job_id = await insert_job_with_run(engine)

        async def finish_late() -> None:
            async with engine.begin() as connection:
                await connection.execute(delete(permits))
                await connection.execute(job_records.update().values(status="succeeded"))
            await set_procrastinate_status(engine, procrastinate_job_id, "succeeded")

        await run_recovery(engine, after_read=finish_late)
        return await read_rows_of(engine, job_records), await read_procrastinate_statuses(engine)

    [record], statuses = asyncio.run(recover_and_read())

    assert (record["status"], record["rescues_count"]) == ("succeeded", 0)
    assert statuses == ["succeeded"]
    assert get_package_log_lines(caplog) == []


@pytest.mark.main_case
def test_stale_worker_changes_nothing_after_rescue_and_new_run_goes_on(engine: AsyncEngine):
    async def rescue_during_job_iteration():
        # The rows of the job records, then those of the permits
        rows_after_rescue: list[Sequence[RowMapping]] = []

        async def rescue_and_go_on(
            state: ImportState, context: JobIterationContext[ImportInput]
        ) -> IterationResult[ImportState]:
            await run_recovery(engine)
            rows_after_rescue.extend(await read_rows_of_tables(engine, job_records, permits))
            return await go_on(state, context)

        definition = ImportWithSteps(go_on, rescue_and_go_on, finish)
        job_runner = make_job_runner(engine, definition, settings=EACH_TIME_CHECKPOINT_SETTINGS)
        job_id, old_procrastinate_job_id = await insert_job_with_run(engine)
        await job_runner.run(job_id, procrastinate_job_id=old_procrastinate_job_id, should_stop=should_stop_by_default)
        rows_after_stale_write = await read_rows_of_tables(engine, job_records, permits)

        # As Procrastinate's worker finishes it
        with pytest.raises(ConnectorException):
            async with AsyncSession(engine) as session, session.begin():
                await ProcrastinateJobWriter().finish_job(session, old_procrastinate_job_id, status=Status.SUCCEEDED)
        statuses_after_late_finish = await read_procrastinate_statuses(engine)

        [permit] = await read_rows_of(engine, permits)
        await job_runner.run(
            job_id, procrastinate_job_id=permit["procrastinate_job_id"], should_stop=should_stop_by_default
        )
        return (
            rows_after_rescue,
            rows_after_stale_write,
            statuses_after_late_finish,
            definition.received_states,
            await read_rows_of(engine, job_records),
        )

    rows_after_rescue, rows_after_stale_write, statuses_after_late_finish, received_states, [record] = asyncio.run(
        rescue_during_job_iteration()
    )

    assert rows_after_stale_write == rows_after_rescue
    assert statuses_after_late_finish == ["failed", "todo"]
    # The job iteration that the stale worker could not save runs again, from the last checkpoint.
    assert [state.next_page for state in received_states] == [1, 2, 2]
    assert (record["status"], record["rescues_count"]) == ("succeeded", 1)


@pytest.mark.main_case
def test_rescue_that_is_cut_before_finish_is_not_made_again(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    async def cut_and_recover_again():
        await insert_job_with_run(engine)
        with monkeypatch.context() as patch:
            patch.setattr(
                RecoveryWriter, "finish_stalled_procrastinate_job", AsyncMock(side_effect=asyncio.CancelledError)
            )
            with pytest.raises(asyncio.CancelledError):
                await run_recovery(engine)
        statuses_after_cut = await read_procrastinate_statuses(engine)
        await run_recovery(engine)
        return statuses_after_cut, await read_procrastinate_statuses(engine), await read_rows_of(engine, job_records)

    statuses_after_cut, statuses, [record] = asyncio.run(cut_and_recover_again())

    assert statuses_after_cut == ["doing", "todo"]
    assert statuses == ["failed", "todo"]
    assert record["rescues_count"] == 1
    assert len(get_package_log_lines(caplog)) == 1


@pytest.mark.main_case
def test_error_of_connection_of_procrastinate_is_logged_by_its_classes_only(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    # As Procrastinate wraps an error of Psycopg
    connection_error = ConnectorException()
    connection_error.__cause__ = psycopg.OperationalError('connection failed for user "secret-user"')
    monkeypatch.setattr(JobManager, "get_stalled_jobs", AsyncMock(side_effect=connection_error))

    async def recover_and_read():
        await insert_job_record(engine, tenant="acme")
        await insert_waiting_job(engine, tenant="acme")
        await run_recovery(engine)
        return await read_rows_of(engine, waiting_entries)

    entries = asyncio.run(recover_and_read())

    # The repairs after the failed one were made.
    assert len(entries) == 2
    [error_line] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_line.getMessage() == (
        "The recovery task could not read the stalled Procrastinate jobs. The classes of the error:"
        " ConnectorException, OperationalError"
    )
    assert error_line.exc_info is None


@pytest.mark.main_case
def test_locked_submitted_job_is_left_for_later_tick_and_holds_up_no_other_repair(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
):
    async def recover_beside_lock_and_after_it():
        locked_job_id, locked_procrastinate_job_id = await insert_job_with_run(engine)
        await insert_job_with_run(engine)
        waiting_job_id = await insert_waiting_job(engine, submitted_at=await read_database_time(engine))
        await insert_job_record(engine, status="running")
        # As of a worker whose connection died in the middle of a write
        async with AsyncSession(engine) as session:
            await session.execute(select(job_records).where(job_records.c.id == locked_job_id).with_for_update())
            await run_recovery(engine, ImportContacts())
        rows_beside_lock = await read_rows_of_tables(engine, job_records, permits)
        lines_beside_lock = get_package_log_lines(caplog)
        statuses_beside_lock = await read_procrastinate_statuses(engine)
        await run_recovery(engine, ImportContacts())
        return (
            locked_job_id,
            locked_procrastinate_job_id,
            waiting_job_id,
            rows_beside_lock,
            statuses_beside_lock,
            lines_beside_lock,
            await read_rows_of(engine, job_records),
        )

    (
        locked_job_id,
        locked_procrastinate_job_id,
        waiting_job_id,
        [records_beside_lock, permits_beside_lock],
        statuses_beside_lock,
        lines_beside_lock,
        records,
    ) = asyncio.run(recover_beside_lock_and_after_it())

    # The locked one, the rescued one, the one with the missed dispatch, and the one that was put back and dispatched
    assert [(record["status"], record["rescues_count"]) for record in records_beside_lock] == [
        ("running", 0),
        ("pending", 1),
        ("pending", 0),
        ("pending", 0),
    ]
    assert waiting_job_id in {permit["job_id"] for permit in permits_beside_lock}
    assert len(permits_beside_lock) == 4
    # The stalled Procrastinate job stays as it is, so that the next tick finds it.
    assert statuses_beside_lock == ["doing", "failed", "todo", "todo", "todo"]
    assert (
        logging.DEBUG,
        (
            f"The recovery task leaves out the submitted job {locked_job_id} of the stalled Procrastinate job"
            f" {locked_procrastinate_job_id}, since another transaction has locked its job record"
        ),
    ) in lines_beside_lock
    assert [record["rescues_count"] for record in records] == [1, 1, 0, 0]


# ---- Side cases ----


# Without the maximum, one tick after a large crash would take the time of the other repairs.
@pytest.mark.side_case
def test_one_tick_rescues_at_most_its_maximum(engine: AsyncEngine):
    async def recover_and_read():
        for _ in range(3):
            await insert_job_with_run(engine)
        await run_recovery(
            engine,
            settings=JobSchedulerSettings(
                recovery_batch_size=1, recovery_max_rows_per_run=2, recovery_max_delay_seconds=0
            ),
        )
        return [record["rescues_count"] for record in await read_rows_of(engine, job_records)]

    rescues_counts = asyncio.run(recover_and_read())

    assert rescues_counts == [1, 1, 0]


# Without its text and traceback, a bug in this read could hardly be found.
@pytest.mark.side_case
def test_error_without_address_in_read_of_stalled_jobs_is_logged_as_it_is(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(JobManager, "get_stalled_jobs", AsyncMock(side_effect=RuntimeError("the read failed")))

    asyncio.run(run_recovery(engine))

    [error_line] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_line.getMessage() == "The recovery task could not go on with the stalled Procrastinate jobs"
    assert error_line.exc_info is not None
    assert str(error_line.exc_info[1]) == "the read failed"


# The line would otherwise name a submitted job that does not exist.
@pytest.mark.side_case
def test_error_in_finish_of_stalled_wake_up_is_logged_with_its_procrastinate_job(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(ProcrastinateJobWriter, "finish_job", AsyncMock(side_effect=RuntimeError("the write failed")))

    async def insert_and_recover():
        procrastinate_job_id = await insert_procrastinate_job(engine, task_name="procrastinate_iteration.wake_up")
        await run_recovery(engine)
        return procrastinate_job_id

    procrastinate_job_id = asyncio.run(insert_and_recover())

    [error_line] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_line.getMessage() == (
        f"The recovery task could not repair the stalled Procrastinate job {procrastinate_job_id}"
    )
