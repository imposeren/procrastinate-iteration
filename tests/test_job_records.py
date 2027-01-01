"""Tests of reading one submitted job, and of the list of a tenant's unfinished watched ones.

Docs: architecture/jobs/interfaces.md#operations-for-the-host-app
Docs: architecture/jobs/observability.md#the-end-cause
"""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from database_rows import insert_job_record
from job_runs import make_job_scheduler
from procrastinate_iteration._internal.compat import uuid7
from procrastinate_iteration.errors import CallOutcome
from procrastinate_iteration.submitted_jobs import (
    DoneWork,
    EndCause,
    JobEnding,
    JobStatus,
    LastError,
    LastErrorKind,
    LimitName,
    PendingReason,
    ProgressSummary,
    SubmittedJob,
)

# A read works in every phase, so no test here enters the job scheduler.


async def read_job(engine: AsyncEngine, job_id: UUID) -> SubmittedJob | None:
    async with AsyncSession(engine) as session:
        return await make_job_scheduler(engine).read(job_id, session=session)


async def list_unfinished_watched_jobs(engine: AsyncEngine, tenant: str) -> Sequence[SubmittedJob]:
    async with AsyncSession(engine) as session:
        return await make_job_scheduler(engine).list_unfinished_watched_jobs(tenant, session=session)


# ---- Main cases ----


@pytest.mark.main_case
def test_read_of_new_job_has_empty_progress(engine: AsyncEngine):
    async def insert_and_read():
        job_id = await insert_job_record(engine, job_definition_name="import-contacts", tenant="acme")
        return job_id, await read_job(engine, job_id)

    job_id, submitted_job = asyncio.run(insert_and_read())

    assert submitted_job == SubmittedJob(
        id=job_id,
        job_definition_name="import-contacts",
        tenant="acme",
        is_watched=False,
        status=JobStatus.PENDING,
        progress_summary=ProgressSummary(
            finished_iterations_count=0, procrastinate_jobs_count=0, last_checkpoint_at=None, done_work=None
        ),
        pending_reason=None,
        usage_guard_reason=None,
        ending=None,
    )


@pytest.mark.main_case
def test_read_of_pending_job_gives_progress_and_pending_reason(engine: AsyncEngine):
    last_checkpoint_at = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

    async def insert_and_read():
        job_id = await insert_job_record(
            engine,
            job_definition_name="import-contacts",
            tenant="acme",
            is_watched=True,
            pending_reason="usage-guard",
            usage_guard_reason="low-budget",
            finished_iterations_count=7,
            procrastinate_jobs_count=2,
            last_checkpoint_at=last_checkpoint_at,
            done_count=350,
            total_count=900,
            # The last error shows only in an ending.
            last_error_kind="temporary",
            last_error_outcome="unknown",
        )
        return job_id, await read_job(engine, job_id)

    job_id, submitted_job = asyncio.run(insert_and_read())

    assert submitted_job == SubmittedJob(
        id=job_id,
        job_definition_name="import-contacts",
        tenant="acme",
        is_watched=True,
        status=JobStatus.PENDING,
        progress_summary=ProgressSummary(
            finished_iterations_count=7,
            procrastinate_jobs_count=2,
            last_checkpoint_at=last_checkpoint_at,
            done_work=DoneWork(done_count=350, total_count=900),
        ),
        pending_reason=PendingReason.USAGE_GUARD,
        usage_guard_reason="low-budget",
        ending=None,
    )


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("stored_values", "status", "ending"),
    [
        pytest.param(
            {
                "status": "succeeded",
                "end_cause": "finished",
                "end_reason": "nothing-new",
                "end_details": {"skipped": ["a"]},
            },
            JobStatus.SUCCEEDED,
            JobEnding(cause=EndCause.FINISHED, reason="nothing-new", details={"skipped": ["a"]}),
            id="finished-with-reason-and-details",
        ),
        pytest.param(
            {
                "status": "failed",
                "end_cause": "permanent-error",
                "end_reason": "list-deleted",
                "end_item_name": "customers",
                "end_outcome": "no-effect",
                "last_error_kind": "permanent",
                "last_error_outcome": "no-effect",
            },
            JobStatus.FAILED,
            JobEnding(
                cause=EndCause.PERMANENT_ERROR,
                reason="list-deleted",
                item_name="customers",
                outcome=CallOutcome.NO_EFFECT,
                last_error=LastError(kind=LastErrorKind.PERMANENT, outcome=CallOutcome.NO_EFFECT),
            ),
            id="permanent-error",
        ),
        pytest.param(
            {
                "status": "failed",
                "end_cause": "limit",
                "end_limit_name": "temporary-errors",
                "last_error_kind": "unexpected",
            },
            JobStatus.FAILED,
            JobEnding(
                cause=EndCause.LIMIT,
                limit_name=LimitName.TEMPORARY_ERRORS,
                last_error=LastError(kind=LastErrorKind.UNEXPECTED, outcome=None),
            ),
            id="limit",
        ),
        pytest.param(
            {"status": "failed", "end_cause": "saved-state-version", "end_saved_state_version": 3},
            JobStatus.FAILED,
            JobEnding(cause=EndCause.SAVED_STATE_VERSION, saved_state_version=3),
            id="saved-state-version",
        ),
    ],
)
def test_read_of_ended_job_gives_ending(
    engine: AsyncEngine, stored_values: dict[str, object], status: JobStatus, ending: JobEnding
):
    async def insert_and_read():
        return await read_job(engine, await insert_job_record(engine, **stored_values))

    submitted_job = asyncio.run(insert_and_read())

    assert submitted_job is not None
    assert submitted_job.status is status
    assert submitted_job.ending == ending


@pytest.mark.main_case
def test_list_gives_unfinished_watched_jobs_of_tenant_from_oldest(engine: AsyncEngine):
    async def insert_and_list():
        newer_job_id = await insert_job_record(
            engine, is_watched=True, submitted_at=datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
        )
        older_job_id = await insert_job_record(
            engine, is_watched=True, status="running", submitted_at=datetime(2026, 12, 30, 11, 0, tzinfo=UTC)
        )
        await insert_job_record(engine, is_watched=False)
        await insert_job_record(engine, is_watched=True, tenant="globex")
        await insert_job_record(engine, is_watched=True, status="succeeded", end_cause="finished")
        expected_jobs = [await read_job(engine, older_job_id), await read_job(engine, newer_job_id)]
        return expected_jobs, await list_unfinished_watched_jobs(engine, "acme")

    expected_jobs, listed_jobs = asyncio.run(insert_and_list())

    assert listed_jobs == expected_jobs


# ---- Side cases ----


@pytest.mark.side_case
def test_read_of_unknown_id_gives_none(engine: AsyncEngine):
    submitted_job = asyncio.run(read_job(engine, uuid7()))

    assert submitted_job is None


@pytest.mark.side_case
def test_done_work_without_total_is_read(engine: AsyncEngine):
    async def insert_and_read():
        return await read_job(engine, await insert_job_record(engine, done_count=0))

    submitted_job = asyncio.run(insert_and_read())

    assert submitted_job is not None
    assert submitted_job.progress_summary.done_work == DoneWork(done_count=0, total_count=None)


@pytest.mark.side_case
def test_read_of_status_of_newer_release_raises(engine: AsyncEngine):
    async def insert_and_read():
        await read_job(engine, await insert_job_record(engine, status="from-newer-release"))

    with pytest.raises(ValueError) as error_info:
        asyncio.run(insert_and_read())

    assert str(error_info.value) == "'from-newer-release' is not a valid JobStatus"
