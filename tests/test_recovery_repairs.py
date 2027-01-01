"""Tests of the recovery task's repairs after the rescue, of its limits, and of the run of one tick.

Docs: architecture/jobs/recovery.md#the-recovery-task
Docs: architecture/jobs/fairness.md#latency-sensitive-work-that-waits-too-long
Docs: architecture/jobs/releases.md#a-retired-or-renamed-job-definition
Docs: architecture/jobs/observability.md#progress
Docs: behavior/jobs.md#waiting-too-long
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from crm_jobs import (
    CheckingUsageGuard,
    ImportContacts,
    ImportDeals,
    ImportInput,
    ImportState,
    ImportWithSteps,
    finish,
    wait_for_cancellation,
)
from database_rows import (
    insert_dispatched_job,
    insert_job_record,
    insert_job_with_run,
    insert_procrastinate_job,
    insert_waiting_job,
    read_database_time,
    read_procrastinate_jobs,
    read_rows_of,
    read_rows_of_tables,
    set_procrastinate_status,
)
from host_code import (
    HookPart,
    RowWritingHook,
    break_deferred_constraint,
    read_host_app_texts,
    run_failing_statement,
    wait_for_cancellation_in_host_code,
)
from job_runs import ONE_SECOND_TIMEOUT_SETTINGS, make_job_runner, run_recovery, should_stop_by_default
from log_lines import get_package_log_lines
from procrastinate_iteration._internal.recovery import recovery, recovery_writes
from procrastinate_iteration._internal.storage.tables import job_records, permits, waiting_entries, wake_ups
from procrastinate_iteration.definitions import IterationResult, JobIterationContext, JobKind
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.usage_guard import Go
from times import WAIT_TIMEOUT_S

pytestmark = pytest.mark.usefixtures("log_debug_lines")

LIVE_HEARTBEAT_AGE = timedelta(seconds=5)
"""How old the last heartbeat of a worker that still runs is."""

MISSING_PROCRASTINATE_JOB_ID = 1_000_000
"""An ID that no Procrastinate job has."""


async def insert_wake_up(engine: AsyncEngine, *, tenant: str, due_at: datetime, procrastinate_job_id: int) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            insert(wake_ups).values(tenant=tenant, due_at=due_at, procrastinate_job_id=procrastinate_job_id)
        )


async def read_all_rows(engine: AsyncEngine) -> list[Any]:
    """Return five lists of rows: job records, permits, waiting entries, wake-ups, and Procrastinate's jobs."""
    return [
        *await read_rows_of_tables(engine, job_records, permits, waiting_entries, wake_ups),
        await read_procrastinate_jobs(engine),
    ]


def make_add_entry_that_fails_for(failing_tenant: str) -> Callable[..., Awaitable[None]]:
    """Make an `add_entry` that raises for one tenant, and works for the others."""
    add_entry = recovery_writes.add_entry

    async def add_entry_or_fail(session: AsyncSession, *, tenant: str, **arguments: Any) -> None:
        if tenant == failing_tenant:
            raise RuntimeError("the entry failed")
        await add_entry(session, tenant=tenant, **arguments)

    return add_entry_or_fail


# ---- Main cases ----


@pytest.mark.main_case
def test_lost_wake_up_is_replaced_and_its_missed_dispatch_made(engine: AsyncEngine):
    async def recover_and_read():
        now = await read_database_time(engine)
        past_due_at = now - timedelta(hours=1)
        await insert_wake_up(
            engine,
            tenant="acme",
            due_at=past_due_at,
            procrastinate_job_id=MISSING_PROCRASTINATE_JOB_ID,
        )
        due_job_id = await insert_waiting_job(engine, tenant="acme", due_at=past_due_at)
        await insert_waiting_job(engine, tenant="acme", due_at=now + timedelta(hours=1))
        await run_recovery(engine, ImportContacts())
        return (
            now,
            due_job_id,
            await read_rows_of(engine, wake_ups),
            await read_rows_of(engine, permits),
            await read_procrastinate_jobs(engine),
        )

    now, due_job_id, [wake_up], [permit], procrastinate_jobs = asyncio.run(recover_and_read())

    [new_wake_up_job] = [
        job
        for job in procrastinate_jobs
        if (job["task_name"], job["status"]) == ("procrastinate_iteration.wake_up", "todo")
    ]
    assert wake_up == {
        "tenant": "acme",
        "due_at": now + timedelta(hours=1),
        "procrastinate_job_id": new_wake_up_job["id"],
    }
    assert permit["job_id"] == due_job_id


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("insert_job", "expected_changes"),
    [
        pytest.param(
            partial(insert_job_with_run, procrastinate_status="failed"),
            {"runs_without_progress_count": 3, "last_error_kind": "unexpected", "last_error_outcome": None},
            id="failed",
        ),
        # As after a worker that does not know the job definition
        pytest.param(partial(insert_job_with_run, procrastinate_status="succeeded"), {}, id="succeeded"),
        pytest.param(partial(insert_dispatched_job, procrastinate_job_id=MISSING_PROCRASTINATE_JOB_ID), {}, id="gone"),
        pytest.param(insert_job_record, {}, id="no-permit"),
    ],
)
def test_submitted_job_that_nothing_runs_is_put_back(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    insert_job: Callable[..., Awaitable[object]],
    expected_changes: dict[str, object],
):
    async def recover_and_read():
        await insert_job(
            engine,
            # Unknown here, so it stays on the waiting list
            job_definition_name="import-from-newer-release",
            tenant="acme",
            kind="latency-sensitive",
            status="running",
            pending_reason=None,
            rescues_count=1,
            runs_without_progress_count=2,
            last_error_kind="temporary",
            last_error_outcome="unknown",
            saved_state={"next_page": 3},
        )
        [record_before] = await read_rows_of(engine, job_records)
        await run_recovery(engine)
        return (
            record_before,
            await read_rows_of(engine, job_records),
            await read_rows_of(engine, waiting_entries),
            await read_rows_of(engine, permits),
            await read_database_time(engine),
        )

    record_before, [record], [entry], permit_rows, read_at = asyncio.run(recover_and_read())

    job_id = record_before["id"]
    assert record == dict(record_before) | {"status": "pending"} | expected_changes
    assert (entry["job_id"], entry["tenant"], entry["kind"]) == (job_id, "acme", "latency-sensitive")
    assert entry["due_at"] == entry["entered_at"]
    assert entry["due_at"] <= read_at
    assert permit_rows == []
    assert get_package_log_lines(caplog)[0] == (
        logging.INFO,
        (
            f"The submitted job {job_id} of `import-from-newer-release` for the tenant acme had no Procrastinate job,"
            " and is back on the waiting list"
        ),
    )


@pytest.mark.main_case
def test_failed_run_at_limit_ends_submitted_job(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def recover_and_read():
        job_id, _ = await insert_job_with_run(
            engine,
            procrastinate_status="failed",
            job_definition_name="import-with-steps",
            tenant="acme",
            runs_without_progress_count=2,
        )
        await run_recovery(
            engine, settings=JobSchedulerSettings(job_max_runs_without_progress=3, recovery_max_delay_seconds=0)
        )
        return job_id, await read_all_rows(engine)

    job_id, [[record], permit_rows, entries, _, _] = asyncio.run(recover_and_read())

    assert (record["status"], record["end_cause"], record["end_limit_name"]) == (
        "failed",
        "limit",
        "runs-without-progress",
    )
    assert record["runs_without_progress_count"] == 3
    assert (record["last_error_kind"], record["last_error_outcome"]) == ("unexpected", None)
    assert (permit_rows, entries) == ([], [])
    assert get_package_log_lines(caplog) == [
        (
            logging.ERROR,
            (
                f"The submitted job {job_id} of `import-with-steps` for the tenant acme ended as failed after 0 calls"
                " to external services, since it reached a limit after an unexpected error. The end cause: limit"
                " (runs-without-progress)"
            ),
        )
    ]
    assert caplog.records[0].exc_info is None


@pytest.mark.main_case
def test_job_iteration_that_ends_its_run_each_time_reaches_limit(engine: AsyncEngine):
    async def exit_process(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        raise SystemExit

    # A third job iteration would find no step.
    definition = ImportWithSteps(exit_process, exit_process)
    settings = JobSchedulerSettings(job_max_runs_without_progress=2, recovery_max_delay_seconds=0)

    async def run_and_recover_twice():
        job_runner = make_job_runner(engine, definition, settings=settings)
        await insert_job_with_run(engine, heartbeat_age=LIVE_HEARTBEAT_AGE)
        for _ in range(2):
            [permit] = await read_rows_of(engine, permits)
            with pytest.raises(SystemExit):
                await job_runner.run(
                    permit["job_id"],
                    procrastinate_job_id=permit["procrastinate_job_id"],
                    should_stop=should_stop_by_default,
                )
            # As Procrastinate's worker finishes it
            await set_procrastinate_status(engine, permit["procrastinate_job_id"], "failed")
            await run_recovery(engine, definition, settings=settings)
        return await read_rows_of(engine, job_records), await read_rows_of(engine, permits)

    [record], permit_rows = asyncio.run(run_and_recover_twice())

    assert (record["status"], record["end_limit_name"]) == ("failed", "runs-without-progress")
    assert permit_rows == []


@pytest.mark.main_case
def test_aborted_job_iteration_runs_again_after_repair(engine: AsyncEngine):
    async def abort_and_recover():
        started = asyncio.Event()

        async def start_and_wait(
            state: ImportState, context: JobIterationContext[ImportInput]
        ) -> IterationResult[ImportState]:
            started.set()
            return await wait_for_cancellation(state, context)

        definition = ImportWithSteps(start_and_wait, finish)
        job_runner = make_job_runner(engine, definition)
        job_id, procrastinate_job_id = await insert_job_with_run(engine, procrastinate_status="aborted")
        run_task = asyncio.create_task(
            job_runner.run(job_id, procrastinate_job_id=procrastinate_job_id, should_stop=should_stop_by_default)
        )
        await started.wait()
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

        await run_recovery(engine, definition)
        [permit] = await read_rows_of(engine, permits)
        await job_runner.run(
            job_id, procrastinate_job_id=permit["procrastinate_job_id"], should_stop=should_stop_by_default
        )
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(abort_and_recover())

    assert (record["status"], record["rescues_count"], record["runs_without_progress_count"]) == ("succeeded", 0, 0)


@pytest.mark.main_case
def test_submitted_job_with_live_procrastinate_job_is_left_alone(engine: AsyncEngine):
    async def recover_and_read():
        await insert_job_with_run(engine, procrastinate_status="todo", heartbeat_age=LIVE_HEARTBEAT_AGE)
        rows_before = await read_all_rows(engine)
        await run_recovery(engine)
        return rows_before, await read_all_rows(engine)

    rows_before, rows_after = asyncio.run(recover_and_read())

    assert rows_after == rows_before


@pytest.mark.main_case
def test_two_ticks_at_same_time_put_back_once(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def recover_twice_at_once():
        await insert_job_record(engine, status="running")
        await asyncio.gather(run_recovery(engine), run_recovery(engine))
        return await read_rows_of(engine, waiting_entries)

    entries = asyncio.run(recover_twice_at_once())

    assert len(entries) == 1
    assert len([line for _, line in get_package_log_lines(caplog) if "is back on the waiting list" in line]) == 1


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("procrastinate_status", "expected_permits_count"),
    [pytest.param("failed", 0, id="finished"), pytest.param("doing", 1, id="running")],
)
def test_permit_of_ended_submitted_job_is_released_once_its_run_is_over(
    engine: AsyncEngine, procrastinate_status: str, expected_permits_count: int
):
    async def recover_and_read():
        await insert_job_with_run(
            engine,
            status="succeeded",
            procrastinate_status=procrastinate_status,
            heartbeat_age=LIVE_HEARTBEAT_AGE,
        )
        records_before = await read_rows_of(engine, job_records)
        await run_recovery(engine)
        return records_before, await read_rows_of(engine, job_records), await read_rows_of(engine, permits)

    records_before, records_after, permit_rows = asyncio.run(recover_and_read())

    assert records_after == records_before
    assert len(permit_rows) == expected_permits_count


@pytest.mark.main_case
def test_permit_without_run_goes_when_its_submitted_job_has_entry(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
):
    async def recover_and_read():
        job_id, _ = await insert_job_with_run(
            engine, status="pending", procrastinate_status="failed", job_definition_name="import-from-newer-release"
        )
        entered_at = await read_database_time(engine)
        async with engine.begin() as connection:
            await connection.execute(
                insert(waiting_entries).values(
                    job_id=job_id, tenant="acme", kind="latency-sensitive", entered_at=entered_at, due_at=entered_at
                )
            )
        rows_before = await read_rows_of_tables(engine, job_records, waiting_entries)
        await run_recovery(engine)
        rows_after = await read_rows_of_tables(engine, job_records, waiting_entries)
        return job_id, rows_before, rows_after, await read_rows_of(engine, permits)

    job_id, rows_before, rows_after, permit_rows = asyncio.run(recover_and_read())

    assert permit_rows == []
    assert rows_after == rows_before
    assert (
        logging.INFO,
        f"The permit of the submitted job {job_id}, which no run used, is released",
    ) in get_package_log_lines(caplog)


@pytest.mark.main_case
def test_submitted_job_that_begins_after_read_of_batch_does_not_end(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    read_job_candidates = recovery.read_job_candidates

    async def read_and_begin(session: AsyncSession, condition: Any, **arguments: Any) -> Sequence[Any]:
        candidates = await read_job_candidates(session, condition, **arguments)
        if candidates:
            async with engine.begin() as connection:
                await connection.execute(update(job_records).values(status="running"))
        return candidates

    monkeypatch.setattr(recovery, "read_job_candidates", read_and_begin)

    async def recover_and_read():
        await insert_job_with_run(engine, status="pending", procrastinate_status="todo", rescues_count=3)
        await run_recovery(engine, settings=JobSchedulerSettings(job_max_rescues=3, recovery_max_delay_seconds=0))
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(recover_and_read())

    assert (record["status"], record["end_cause"]) == ("running", None)
    assert get_package_log_lines(caplog) == []


@pytest.mark.main_case
def test_submitted_job_that_waited_for_too_long_ends_in_place_of_its_new_entry(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
):
    async def recover_and_read():
        job_id = await insert_job_record(
            engine,
            job_definition_name="import-contacts",
            tenant="acme",
            kind="latency-sensitive",
            status="running",
            submitted_at=await read_database_time(engine) - timedelta(seconds=601),
        )
        await run_recovery(
            engine,
            ImportContacts(),
            settings=JobSchedulerSettings(latency_sensitive_job_max_wait_seconds=600, recovery_max_delay_seconds=0),
        )
        return job_id, await read_rows_of(engine, job_records), await read_procrastinate_jobs(engine)

    job_id, [record], procrastinate_jobs = asyncio.run(recover_and_read())

    assert (record["status"], record["end_limit_name"]) == ("failed", "waiting-time")
    assert procrastinate_jobs == []
    # No line says that it is back on the waiting list.
    assert get_package_log_lines(caplog) == [
        (
            logging.INFO,
            (
                f"The submitted job {job_id} of `import-contacts` for the tenant acme ended as failed after 0 calls to"
                " external services, with the end cause: limit (waiting-time)"
            ),
        )
    ]


@pytest.mark.main_case
@pytest.mark.parametrize(
    (
        "is_dispatched",
        "submit_age_s",
        "rescues_count",
        "last_error_kind",
        "expected_limit_name",
        "expected_level",
        "expected_text_end",
    ),
    [
        pytest.param(
            True,
            601,
            0,
            None,
            "waiting-time",
            logging.INFO,
            "with the end cause: limit (waiting-time)",
            id="waiting-time-dispatched",
        ),
        pytest.param(
            False,
            601,
            0,
            None,
            "waiting-time",
            logging.INFO,
            "with the end cause: limit (waiting-time)",
            id="waiting-time-waiting",
        ),
        pytest.param(
            True,
            601,
            0,
            "unexpected",
            "waiting-time",
            logging.ERROR,
            "since it reached a limit after an unexpected error. The end cause: limit (waiting-time)",
            id="waiting-time-after-unexpected-error-dispatched",
        ),
        pytest.param(
            True,
            0,
            3,
            None,
            "rescues",
            logging.ERROR,
            "since its workers were killed too often. The end cause: limit (rescues)",
            id="rescues-dispatched",
        ),
        pytest.param(
            True,
            601,
            3,
            "unexpected",
            "rescues",
            logging.ERROR,
            "since its workers were killed too often. The end cause: limit (rescues)",
            id="both-dispatched",
        ),
    ],
)
def test_pending_submitted_job_at_limit_ends(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    is_dispatched: bool,
    submit_age_s: int,
    rescues_count: int,
    last_error_kind: str | None,
    expected_limit_name: str,
    expected_level: int,
    expected_text_end: str,
):
    async def recover_and_read():
        now = await read_database_time(engine)
        changed_values: dict[str, Any] = {
            "tenant": "acme",
            "job_definition_name": "import-with-steps",
            "status": "pending",
            "submitted_at": now - timedelta(seconds=submit_age_s),
            "rescues_count": rescues_count,
            "last_error_kind": last_error_kind,
            "external_calls_count": 4,
        }
        if is_dispatched:
            job_id, _ = await insert_job_with_run(engine, procrastinate_status="todo", **changed_values)
        else:
            job_id = await insert_waiting_job(engine, due_at=now + timedelta(hours=1), **changed_values)
        await run_recovery(
            engine,
            settings=JobSchedulerSettings(
                job_max_rescues=3, latency_sensitive_job_max_wait_seconds=600, recovery_max_delay_seconds=0
            ),
        )
        return job_id, await read_all_rows(engine)

    job_id, [[record], permit_rows, entries, _, _] = asyncio.run(recover_and_read())

    assert (record["status"], record["end_cause"], record["end_limit_name"]) == (
        "failed",
        "limit",
        expected_limit_name,
    )
    assert record["last_error_kind"] == last_error_kind
    assert (permit_rows, entries) == ([], [])
    assert get_package_log_lines(caplog) == [
        (
            expected_level,
            (
                f"The submitted job {job_id} of `import-with-steps` for the tenant acme ended as failed after 4 calls"
                f" to external services, {expected_text_end}"
            ),
        )
    ]


@pytest.mark.main_case
@pytest.mark.parametrize(
    "changed_values",
    [
        pytest.param({"status": "running", "submit_age_s": 3600, "rescues_count": 3}, id="running"),
        pytest.param({"status": "pending", "submit_age_s": 300, "rescues_count": 2}, id="below-limits"),
        pytest.param(
            {"status": "pending", "submit_age_s": 3600, "rescues_count": 0, "kind": JobKind.BATCH}, id="batch"
        ),
    ],
)
def test_other_submitted_job_does_not_end(engine: AsyncEngine, changed_values: dict[str, Any]):
    async def recover_and_read():
        values = dict(changed_values)
        submitted_at = await read_database_time(engine) - timedelta(seconds=values.pop("submit_age_s"))
        await insert_job_with_run(
            engine, procrastinate_status="doing", heartbeat_age=LIVE_HEARTBEAT_AGE, submitted_at=submitted_at, **values
        )
        rows_before = await read_all_rows(engine)
        await run_recovery(
            engine,
            settings=JobSchedulerSettings(
                job_max_rescues=3, latency_sensitive_job_max_wait_seconds=600, recovery_max_delay_seconds=0
            ),
        )
        return rows_before, await read_all_rows(engine)

    rows_before, rows_after = asyncio.run(recover_and_read())

    assert rows_after == rows_before


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("changed_values", "expected_status"),
    [
        pytest.param({"procrastinate_status": "doing", "status": "running"}, "pending", id="rescue"),
        pytest.param(
            {"procrastinate_status": "doing", "status": "running", "rescues_count": 2}, "failed", id="last-rescue"
        ),
        pytest.param({"procrastinate_status": "aborted", "status": "running"}, "pending", id="put-back"),
        pytest.param(
            {"procrastinate_status": "failed", "status": "running", "runs_without_progress_count": 4},
            "failed",
            id="last-run-without-progress",
        ),
        pytest.param({"procrastinate_status": "todo", "status": "pending", "rescues_count": 3}, "failed", id="limit"),
    ],
)
def test_hook_hears_of_each_repair(engine: AsyncEngine, changed_values: dict[str, Any], expected_status: str):
    publishing_hook = RowWritingHook()

    async def recover_and_read():
        await insert_job_with_run(engine, tenant="acme", is_watched=True, **changed_values)
        await run_recovery(engine, publishing_hook=publishing_hook)
        return await read_rows_of(engine, job_records), await read_host_app_texts(engine)

    [record], host_app_texts = asyncio.run(recover_and_read())

    assert record["status"] == expected_status
    assert publishing_hook.calls == [(record["id"], "acme")]
    assert host_app_texts == [f"{expected_status} after 0"]


@pytest.mark.main_case
@pytest.mark.parametrize(
    "last_part",
    [
        pytest.param(run_failing_statement, id="error"),
        pytest.param(break_deferred_constraint, id="deferred-constraint"),
    ],
)
@pytest.mark.parametrize(
    ("changed_values", "expected_status"),
    [
        pytest.param({"procrastinate_status": "doing", "status": "running"}, "pending", id="rescue"),
        pytest.param({"procrastinate_status": "aborted", "status": "running"}, "pending", id="put-back"),
        pytest.param({"procrastinate_status": "todo", "status": "pending", "rescues_count": 3}, "failed", id="limit"),
    ],
)
def test_error_of_hook_keeps_no_repair_from_being_written(
    engine: AsyncEngine, changed_values: dict[str, Any], expected_status: str, last_part: HookPart
):
    publishing_hook = RowWritingHook({f"{expected_status} after 0": last_part})

    async def recover_and_read():
        await insert_job_with_run(engine, tenant="acme", is_watched=True, **changed_values)
        await run_recovery(engine, publishing_hook=publishing_hook)
        return await read_rows_of(engine, job_records), await read_host_app_texts(engine)

    [record], host_app_texts = asyncio.run(recover_and_read())

    assert record["status"] == expected_status
    assert publishing_hook.calls == [(record["id"], "acme")]
    assert host_app_texts == []


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("recovery_publishing_hook_timeout_seconds", "job_iteration_timeout_seconds"),
    [
        # Each case would take longer than the test may with the other one of its two times.
        pytest.param(1, 3600, id="limit-of-recovery"),
        pytest.param(3600, 1, id="shorter-job-iteration"),
    ],
)
def test_hook_that_hangs_keeps_no_stalled_submitted_job_from_its_rescue(
    engine: AsyncEngine, recovery_publishing_hook_timeout_seconds: int, job_iteration_timeout_seconds: int
):
    async def hang(*, job_id: UUID, tenant: str, session: AsyncSession) -> None:
        await wait_for_cancellation_in_host_code(session)

    async def recover_and_read():
        for is_watched in (True, False):
            await insert_job_with_run(engine, is_watched=is_watched)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await run_recovery(
                engine,
                settings=JobSchedulerSettings(
                    job_iteration_timeout_seconds=job_iteration_timeout_seconds,
                    recovery_publishing_hook_timeout_seconds=recovery_publishing_hook_timeout_seconds,
                    job_single_run_timeout_seconds=7200,
                    worker_shutdown_timeout_seconds=7200,
                    recovery_max_delay_seconds=0,
                ),
                publishing_hook=hang,
            )
        return await read_rows_of(engine, job_records)

    records = asyncio.run(recover_and_read())

    assert [(record["status"], record["rescues_count"]) for record in records] == [("pending", 1), ("pending", 1)]


@pytest.mark.main_case
def test_hook_whose_constraint_fails_at_each_commit_keeps_no_submitted_job_from_ending(engine: AsyncEngine):
    async def break_constraint(*, job_id: UUID, tenant: str, session: AsyncSession) -> None:
        await break_deferred_constraint(session)

    # No job iteration runs, since each begin fails.
    definition = ImportWithSteps()
    settings = JobSchedulerSettings(
        job_retry_first_delay_seconds=0,
        job_retry_max_delay_seconds=0,
        job_retry_max_jitter_seconds=0,
        job_max_temporary_errors=2,
    )

    async def run_twice():
        job_runner = make_job_runner(engine, definition, settings=settings, publishing_hook=break_constraint)
        await insert_job_with_run(engine, is_watched=True)
        for _ in range(2):
            [permit] = await read_rows_of(engine, permits)
            await job_runner.run(
                permit["job_id"],
                procrastinate_job_id=permit["procrastinate_job_id"],
                should_stop=should_stop_by_default,
            )
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(run_twice())

    assert (record["status"], record["end_limit_name"]) == ("failed", "temporary-errors")


@pytest.mark.main_case
def test_error_in_one_repair_holds_up_neither_next_row_nor_next_tick(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    async def recover_twice():
        failing_job_id = await insert_job_record(engine, tenant="acme", status="running")
        await insert_job_record(engine, tenant="globex", status="running")
        with monkeypatch.context() as patch:
            patch.setattr(recovery_writes, "add_entry", make_add_entry_that_fails_for("acme"))
            await run_recovery(engine)
        records_after_error = await read_rows_of(engine, job_records)
        await run_recovery(engine)
        return failing_job_id, records_after_error, await read_rows_of(engine, job_records)

    failing_job_id, records_after_error, records = asyncio.run(recover_twice())

    assert [record["status"] for record in records_after_error] == ["running", "pending"]
    assert [record["status"] for record in records] == ["pending", "pending"]
    [error_line] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_line.getMessage() == f"The recovery task could not repair the submitted job {failing_job_id}"
    assert error_line.exc_info is not None


@pytest.mark.main_case
def test_usage_guard_that_hangs_does_not_hold_up_limits(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def recover_and_read():
        waiting_job_id = await insert_waiting_job(engine, job_definition_name="import-deals")
        job_id_at_rescues_limit, _ = await insert_job_with_run(
            engine, status="pending", procrastinate_status="todo", rescues_count=3
        )
        await run_recovery(
            engine,
            ImportDeals(),
            # Four seconds for each part of the tick: enough for the others on a slow machine, and below the time limit
            # of a call of the usage guard
            settings=ONE_SECOND_TIMEOUT_SETTINGS.model_copy(
                update={"job_single_run_timeout_seconds": 16, "job_max_rescues": 3, "recovery_max_delay_seconds": 0}
            ),
            usage_guard=CheckingUsageGuard(Go(), before_answer=asyncio.Event().wait),
        )
        return (
            waiting_job_id,
            job_id_at_rescues_limit,
            {record["id"]: record["status"] for record in await read_rows_of(engine, job_records)},
        )

    waiting_job_id, job_id_at_rescues_limit, status_by_job_id = asyncio.run(recover_and_read())

    assert status_by_job_id == {waiting_job_id: "pending", job_id_at_rescues_limit: "failed"}
    assert [line for level, line in get_package_log_lines(caplog) if level == logging.WARNING] == [
        (
            "The recovery task ran out of time, 4.0 seconds, during this part of its work: the lost wake-ups, the"
            " missed dispatches. Its next run goes on with it"
        )
    ]


# ---- Side cases ----


# A tick runs every minute by default, so a line in each one would hide the lines that matter.
@pytest.mark.side_case
def test_tick_that_finds_nothing_logs_nothing(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    asyncio.run(run_recovery(engine))

    assert get_package_log_lines(caplog) == []


# The waiting submitted jobs of the tenant would otherwise wait for one more tick.
@pytest.mark.side_case
def test_wake_up_of_killed_worker_is_replaced_in_same_tick(engine: AsyncEngine):
    async def recover_and_read():
        now = await read_database_time(engine)
        await insert_wake_up(
            engine,
            tenant="acme",
            due_at=now,
            procrastinate_job_id=await insert_procrastinate_job(
                engine, task_name="procrastinate_iteration.wake_up", args={"tenant": "acme"}
            ),
        )
        await insert_waiting_job(engine, tenant="acme", due_at=now + timedelta(hours=1))
        await run_recovery(engine)
        return now, await read_rows_of(engine, wake_ups)

    now, [wake_up] = asyncio.run(recover_and_read())

    assert wake_up["due_at"] == now + timedelta(hours=1)


# Each tick would otherwise replace wake-ups that still work, and leave more and more Procrastinate jobs behind.
@pytest.mark.side_case
@pytest.mark.parametrize(
    ("procrastinate_status", "delay"),
    [
        pytest.param("todo", timedelta(hours=-1), id="late"),
        pytest.param("doing", timedelta(hours=-1), id="running"),
        pytest.param("failed", timedelta(hours=1), id="time-to-come"),
    ],
)
def test_other_wake_up_is_kept(engine: AsyncEngine, procrastinate_status: str, delay: timedelta):
    async def recover_and_read():
        procrastinate_job_id = await insert_procrastinate_job(
            engine,
            task_name="procrastinate_iteration.wake_up",
            status=procrastinate_status,
            heartbeat_age=LIVE_HEARTBEAT_AGE,
        )
        await insert_wake_up(
            engine,
            tenant="acme",
            due_at=await read_database_time(engine) + delay,
            procrastinate_job_id=procrastinate_job_id,
        )
        wake_ups_before = await read_rows_of(engine, wake_ups)
        await run_recovery(engine)
        return wake_ups_before, await read_rows_of(engine, wake_ups)

    wake_ups_before, wake_ups_after = asyncio.run(recover_and_read())

    assert wake_ups_after == wake_ups_before


# Without the maximum, one tick with a long backlog would take the time of the repairs after it.
@pytest.mark.side_case
def test_one_tick_dispatches_at_most_its_maximum(engine: AsyncEngine):
    async def recover_and_read():
        for _ in range(3):
            await insert_waiting_job(engine)
        await run_recovery(
            engine,
            ImportContacts(),
            settings=JobSchedulerSettings(
                recovery_batch_size=1, recovery_max_rows_per_run=2, recovery_max_delay_seconds=0
            ),
        )
        return await read_rows_of(engine, permits)

    permit_rows = asyncio.run(recover_and_read())

    assert len(permit_rows) == 2


# The log would otherwise tell of a repair that nobody made.
@pytest.mark.side_case
def test_permit_that_is_released_after_read_of_batch_is_no_work(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    read_unused_permits = recovery.read_unused_permits

    async def read_and_delete_permits(session: AsyncSession, *arguments: Any) -> Sequence[Any]:
        unused_permits = await read_unused_permits(session, *arguments)
        async with engine.begin() as connection:
            await connection.execute(delete(permits))
        return unused_permits

    monkeypatch.setattr(recovery, "read_unused_permits", read_and_delete_permits)

    async def recover():
        await insert_job_with_run(engine, status="succeeded", procrastinate_status="failed")
        await run_recovery(engine)

    asyncio.run(recover())

    assert get_package_log_lines(caplog) == []


# The end would otherwise name the waiting time, and hide that the submitted job kept failing.
@pytest.mark.side_case
@pytest.mark.parametrize(
    ("runs_without_progress_count", "expected_limit_name"),
    [pytest.param(1, "waiting-time", id="one-limit"), pytest.param(2, "runs-without-progress", id="both-limits")],
)
def test_limit_on_runs_without_progress_comes_before_waiting_time(
    engine: AsyncEngine, runs_without_progress_count: int, expected_limit_name: str
):
    async def recover_and_read():
        await insert_job_with_run(
            engine,
            procrastinate_status="failed",
            kind="latency-sensitive",
            submitted_at=await read_database_time(engine) - timedelta(seconds=601),
            runs_without_progress_count=runs_without_progress_count,
        )
        await run_recovery(
            engine,
            settings=JobSchedulerSettings(
                job_max_runs_without_progress=3,
                latency_sensitive_job_max_wait_seconds=600,
                recovery_max_delay_seconds=0,
            ),
        )
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(recover_and_read())

    assert (record["status"], record["end_limit_name"]) == ("failed", expected_limit_name)
    assert (record["runs_without_progress_count"], record["last_error_kind"]) == (
        runs_without_progress_count + 1,
        "unexpected",
    )


@pytest.mark.side_case
def test_one_tick_puts_back_at_most_its_maximum_in_batches(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch):
    batch_sizes: list[int] = []
    read_job_candidates = recovery.read_job_candidates

    async def read_and_note_size(session: AsyncSession, condition: Any, **arguments: Any) -> Sequence[Any]:
        candidates = await read_job_candidates(session, condition, **arguments)
        batch_sizes.append(len(candidates))
        return candidates

    monkeypatch.setattr(recovery, "read_job_candidates", read_and_note_size)
    settings = JobSchedulerSettings(recovery_batch_size=2, recovery_max_rows_per_run=3, recovery_max_delay_seconds=0)

    async def recover_twice():
        submitted_at = await read_database_time(engine)
        job_ids: list[UUID] = []
        for _ in range(5):
            # The same time for all, so the ID decides where the next batch begins
            job_ids.append(await insert_job_record(engine, submitted_at=submitted_at, status="running"))
        await run_recovery(engine, settings=settings)
        entries_after_first_tick = await read_rows_of(engine, waiting_entries)
        await run_recovery(engine, settings=settings)
        return job_ids, entries_after_first_tick, await read_rows_of(engine, waiting_entries)

    job_ids, entries_after_first_tick, entries = asyncio.run(recover_twice())

    assert [entry["job_id"] for entry in entries_after_first_tick] == job_ids[:3]
    assert [entry["job_id"] for entry in entries] == job_ids
    # Of each tick: the submitted jobs without a Procrastinate job, then the empty batch of the limits
    assert batch_sizes == [2, 1, 0, 2, 0, 0]


# Rows that fail at each tick would otherwise use up the maximum, and the rows after them would wait forever.
@pytest.mark.side_case
def test_failed_row_does_not_count_toward_maximum(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(recovery_writes, "add_entry", make_add_entry_that_fails_for("acme"))

    async def recover_and_read():
        for tenant in ("acme", "acme", "globex", "globex"):
            await insert_job_record(engine, tenant=tenant, status="running")
        await run_recovery(
            engine,
            settings=JobSchedulerSettings(
                recovery_batch_size=1, recovery_max_rows_per_run=1, recovery_max_delay_seconds=0
            ),
        )
        return [record["status"] for record in await read_rows_of(engine, job_records)]

    statuses = asyncio.run(recover_and_read())

    assert statuses == ["running", "running", "pending", "running"]


@pytest.mark.side_case
def test_wait_for_lock_of_other_row_ends_and_holds_up_no_other_repair(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
):
    async def recover_beside_lock():
        due_at = await read_database_time(engine)
        for tenant in ("acme", "globex"):
            await insert_wake_up(
                engine, tenant=tenant, due_at=due_at, procrastinate_job_id=MISSING_PROCRASTINATE_JOB_ID
            )
        async with AsyncSession(engine) as session:
            await session.execute(select(wake_ups).where(wake_ups.c.tenant == "acme").with_for_update())
            await run_recovery(
                engine, settings=JobSchedulerSettings(lock_wait_timeout_seconds=1, recovery_max_delay_seconds=0)
            )
        return [wake_up["tenant"] for wake_up in await read_rows_of(engine, wake_ups)]

    tenants_of_wake_ups = asyncio.run(recover_beside_lock())

    assert tenants_of_wake_ups == ["acme"]
    [error_line] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_line.getMessage() == "The recovery task could not repair the wake-up of the tenant acme"


@pytest.mark.side_case
def test_cancellation_from_outside_ends_tick_at_once(engine: AsyncEngine):
    async def cancel_during_check():
        check_started = asyncio.Event()

        async def start_and_hang() -> None:
            check_started.set()
            await asyncio.Event().wait()

        await insert_waiting_job(engine, job_definition_name="import-deals")
        await insert_job_record(engine, status="running")
        tick = asyncio.create_task(
            run_recovery(engine, ImportDeals(), usage_guard=CheckingUsageGuard(Go(), before_answer=start_and_hang))
        )
        await check_started.wait()
        tick.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tick
        return [record["status"] for record in await read_rows_of(engine, job_records)]

    statuses = asyncio.run(cancel_during_check())

    assert statuses == ["pending", "running"]


@pytest.mark.side_case
def test_error_of_whole_repair_holds_up_no_other_repair(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(recovery, "read_lost_wake_ups", AsyncMock(side_effect=RuntimeError("the read failed")))

    async def recover_and_read():
        await insert_waiting_job(engine)
        await run_recovery(engine, ImportContacts())
        return await read_rows_of(engine, permits)

    permit_rows = asyncio.run(recover_and_read())

    assert len(permit_rows) == 1
    [error_line] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_line.getMessage() == "The recovery task could not go on with the lost wake-ups"
    assert error_line.exc_info is not None


# A long tick would otherwise hold up the stop of the worker.
@pytest.mark.side_case
def test_tick_ends_before_next_row_when_worker_is_told_to_stop(engine: AsyncEngine):
    async def stop_during_first_repair():
        stop_flag = asyncio.Event()

        async def set_stop_flag(*, job_id: UUID, tenant: str, session: AsyncSession) -> None:
            stop_flag.set()

        for _ in range(2):
            await insert_job_record(engine, is_watched=True, status="running")
        await run_recovery(engine, publishing_hook=set_stop_flag, stop_flag=stop_flag)
        return [record["status"] for record in await read_rows_of(engine, job_records)]

    statuses = asyncio.run(stop_during_first_repair())

    assert statuses == ["pending", "running"]


@pytest.mark.side_case
def test_stop_ends_random_delay_of_tick(engine: AsyncEngine):
    async def stop_during_delay():
        stop_flag = asyncio.Event()
        stop_flag.set()
        await insert_job_record(engine, status="running")
        # Without the stop, the delay would hold up the test run.
        await run_recovery(engine, settings=JobSchedulerSettings(recovery_max_delay_seconds=10**9), stop_flag=stop_flag)
        return [record["status"] for record in await read_rows_of(engine, job_records)]

    statuses = asyncio.run(stop_during_delay())

    assert statuses == ["running"]
