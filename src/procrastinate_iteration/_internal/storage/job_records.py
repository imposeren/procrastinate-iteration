"""Reading and writing job records.

Docs: architecture/jobs/interfaces.md#operations-for-the-host-app
Docs: architecture/jobs/job-record.md
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Self, TypeVar, assert_never
from uuid import UUID

from sqlalchemy import Row, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from procrastinate_iteration._internal.base_errors import ProcrastinateIterationError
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

from .tables import DATABASE_TIME, UNFINISHED_STATUSES, job_records

EnumT = TypeVar("EnumT", bound=StrEnum)

SUBMITTED_JOBS_QUERY = select(
    job_records.c.id,
    job_records.c.job_definition_name,
    job_records.c.tenant,
    job_records.c.is_watched,
    job_records.c.status,
    job_records.c.pending_reason,
    job_records.c.usage_guard_reason,
    job_records.c.finished_iterations_count,
    job_records.c.procrastinate_jobs_count,
    job_records.c.last_checkpoint_at,
    job_records.c.done_count,
    job_records.c.total_count,
    job_records.c.last_error_kind,
    job_records.c.last_error_outcome,
    job_records.c.end_cause,
    job_records.c.end_reason,
    job_records.c.end_item_name,
    job_records.c.end_outcome,
    job_records.c.end_limit_name,
    job_records.c.end_details,
    job_records.c.end_saved_state_version,
)
"""Only the columns that make a `SubmittedJob`.

The input and the saved state, among the others, can be large.
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class LockedJobRecord:
    """What a writer needs of the job record that it has locked."""

    queue: str
    """The submitted job's queue."""

    pending_reason: PendingReason | None
    """What it waits for, as found last."""

    usage_guard_reason: str | None
    """The usage guard's own code, beside the pending reason `usage-guard`."""

    @classmethod
    async def lock(cls, session: AsyncSession, job_id: UUID, *, should_wait: bool = True) -> Self | None:
        """Lock a job record until the transaction ends.

        A transaction takes this lock before it touches the submitted job's entry, its permit or its tenant's wake-up.

        Args:
            session: The session of the transaction.
            job_id: The submitted job's ID.
            should_wait: Whether to wait for another transaction that has locked the job record.

        Returns:
            What stands in the job record, or None when no job record has the ID.

        Raises:
            JobRecordInUseError: Another transaction has locked the job record, and `should_wait` is False.
        """
        row = (
            await session.execute(
                select(job_records.c.queue, job_records.c.pending_reason, job_records.c.usage_guard_reason)
                .where(job_records.c.id == job_id)
                # FOR NO KEY UPDATE, which lets rows that refer to this one be written meanwhile
                .with_for_update(key_share=True, skip_locked=not should_wait)
            )
        ).one_or_none()
        if row is None:
            # Without a wait, a locked job record is skipped, so it looks like a missing one.
            if not should_wait and await session.scalar(select(exists().where(job_records.c.id == job_id))):
                raise JobRecordInUseError
            return None
        return cls(
            queue=row.queue,
            pending_reason=restore_enum(PendingReason, row.pending_reason),
            usage_guard_reason=row.usage_guard_reason,
        )


class JobRecordInUseError(ProcrastinateIterationError):
    """Another transaction has locked the job record: it works on the submitted job, or its connection has died."""


async def read_submitted_job(session: AsyncSession, job_id: UUID) -> SubmittedJob | None:
    """Return one submitted job.

    Args:
        session: The session to read on.
        job_id: The submitted job's ID.

    Returns:
        The submitted job, or None when no job record has the ID.

    Raises:
        ValueError: The job record holds a value that this release does not know, such as a status or an end cause that
            a newer release has written.
    """
    row = (await session.execute(SUBMITTED_JOBS_QUERY.where(job_records.c.id == job_id))).one_or_none()
    return None if row is None else make_submitted_job(row)


async def read_unfinished_watched_jobs(session: AsyncSession, tenant: str) -> Sequence[SubmittedJob]:
    """Return the tenant's watched submitted jobs that have not ended.

    The list holds all of them. Nothing limits their number in this release, which has no limit on the pending submitted
    jobs of a tenant.

    Args:
        session: The session to read on.
        tenant: The tenant that the submits named.

    Returns:
        The submitted jobs, the oldest submit first.

    Raises:
        ValueError: One of the job records holds a value that this release does not know, such as a pending reason that
            a newer release has written.
    """
    return [
        make_submitted_job(row)
        for row in await session.execute(
            SUBMITTED_JOBS_QUERY.where(
                job_records.c.tenant == tenant,
                job_records.c.status.in_(UNFINISHED_STATUSES),
                job_records.c.is_watched,
            ).order_by(job_records.c.submitted_at, job_records.c.id)
        )
    ]


async def count_unfinished_jobs(session: AsyncSession) -> Mapping[str, int]:
    """Count the submitted jobs that have not ended, by the name of their job definition.

    Args:
        session: The session to read on.

    Returns:
        The counts by the registered names, in the order of the names. A name without such a submitted job is not in it.
    """
    name_column = job_records.c.job_definition_name
    return {
        name: jobs_count
        for name, jobs_count in await session.execute(
            select(name_column, func.count())
            .where(job_records.c.status.in_(UNFINISHED_STATUSES))
            .group_by(name_column)
            .order_by(name_column)
        )
    }


async def update_job_record(session: AsyncSession, job_id: UUID, values: Mapping[str, object]) -> datetime:
    """Write columns of a job record.

    Args:
        session: The session of the transaction, which holds the lock on the job record.
        job_id: The submitted job's ID.
        values: The values by the names of their columns.

    Returns:
        The time of the write, by the database's clock.
    """
    return (
        await session.execute(
            update(job_records).where(job_records.c.id == job_id).values(values).returning(DATABASE_TIME)
        )
    ).scalar_one()


def make_ending_values(ending: JobEnding) -> dict[str, object]:
    """Return the columns of a terminal status.

    Args:
        ending: The ending. Its last error is left out, since that has columns of its own.

    Returns:
        The values by the names of their columns.
    """
    return {
        "status": get_terminal_status(ending.cause),
        "pending_reason": None,
        "usage_guard_reason": None,
        "end_cause": ending.cause,
        "end_reason": ending.reason,
        "end_item_name": ending.item_name,
        "end_outcome": ending.outcome,
        "end_limit_name": ending.limit_name,
        "end_details": ending.details,
        "end_saved_state_version": ending.saved_state_version,
    }


def get_terminal_status(cause: EndCause) -> JobStatus:
    """Return the status that a submitted job gets with an end cause.

    Args:
        cause: An end cause that this release writes.

    Returns:
        The terminal status.

    Raises:
        NotImplementedError: No ending of this release has the end cause.
    """
    match cause:
        case EndCause.FINISHED:
            return JobStatus.SUCCEEDED
        case EndCause.PERMANENT_ERROR | EndCause.LIMIT | EndCause.SAVED_STATE_VERSION:
            return JobStatus.FAILED
        case (
            EndCause.PARTLY_MADE
            | EndCause.FAILED_INPUT
            | EndCause.DEADLOCK_RULE
            | EndCause.RETIRED_DEFINITION
            | EndCause.CANCELLED_BY_PERSON
            | EndCause.SUPERSEDED
            | EndCause.CANCELLED_BY_HOST_APP
            | EndCause.SUBMITTED_JOBS_LIMIT
            | EndCause.COST
        ):
            raise NotImplementedError("This release writes no ending with this end cause", cause)
        case _:
            assert_never(cause)


def make_done_work(row: Row[*tuple[Any, ...]]) -> DoneWork | None:
    """Make the done work from the row of a job record.

    Args:
        row: A row with the columns of the done work.

    Returns:
        The done work, or None when the job definition has reported none.
    """
    return None if row.done_count is None else DoneWork(done_count=row.done_count, total_count=row.total_count)


def make_last_error(row: Row[*tuple[Any, ...]]) -> LastError | None:
    """Make the last error from the row of a job record.

    Args:
        row: A row with the columns of the last error.

    Returns:
        The last error, or None when the submitted job has met none.
    """
    if row.last_error_kind is None:
        return None
    return LastError(kind=LastErrorKind(row.last_error_kind), outcome=restore_enum(CallOutcome, row.last_error_outcome))


def make_submitted_job(row: Row[*tuple[Any, ...]]) -> SubmittedJob:
    """Make what a host app gets from a row of `SUBMITTED_JOBS_QUERY`."""
    return SubmittedJob(
        id=row.id,
        job_definition_name=row.job_definition_name,
        tenant=row.tenant,
        is_watched=row.is_watched,
        status=JobStatus(row.status),
        progress_summary=ProgressSummary(
            finished_iterations_count=row.finished_iterations_count,
            procrastinate_jobs_count=row.procrastinate_jobs_count,
            last_checkpoint_at=row.last_checkpoint_at,
            done_work=make_done_work(row),
        ),
        pending_reason=restore_enum(PendingReason, row.pending_reason),
        usage_guard_reason=row.usage_guard_reason,
        ending=None if row.end_cause is None else make_ending(row),
    )


def make_ending(row: Row[*tuple[Any, ...]]) -> JobEnding:
    """Make the ending from the row of a submitted job that has ended."""
    return JobEnding(
        cause=EndCause(row.end_cause),
        reason=row.end_reason,
        details=row.end_details,
        item_name=row.end_item_name,
        outcome=restore_enum(CallOutcome, row.end_outcome),
        limit_name=restore_enum(LimitName, row.end_limit_name),
        saved_state_version=row.end_saved_state_version,
        last_error=make_last_error(row),
    )


def restore_enum(enum_class: type[EnumT], stored_value: str | None) -> EnumT | None:
    """Return the member for the value of a column that may be null.

    Raise `ValueError` when a value has no member.
    """
    return None if stored_value is None else enum_class(stored_value)
