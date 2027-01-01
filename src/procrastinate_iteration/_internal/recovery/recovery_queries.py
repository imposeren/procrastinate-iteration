"""The queries that find the rows for the recovery task to repair.

The conditions of the repairs of a submitted job are asked twice: in the read of a batch, and again under the lock on
the job record. Two are asked once. `make_interrupted_condition` is asked under the lock only, since Procrastinate says
which of its jobs are stalled. The condition of the lost wake-ups is asked in the read only, since a Procrastinate job
that has ended never waits or runs again.

Docs: architecture/jobs/recovery.md#the-recovery-task
Docs: architecture/jobs/fairness.md#latency-sensitive-work-that-waits-too-long
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from procrastinate.jobs import Status
from sqlalchemy import BigInteger, ColumnElement, Text, and_, cast, column, exists, or_, select, table, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from procrastinate_iteration._internal.storage.tables import (
    DATABASE_TIME,
    UNFINISHED_STATUSES,
    job_records,
    permits,
    waiting_entries,
    wake_ups,
)
from procrastinate_iteration.definitions import JobKind
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.submitted_jobs import JobStatus

procrastinate_jobs = table("procrastinate_jobs", column("id", BigInteger), column("status"))
"""Procrastinate's own table, as version 3.12 makes it.

Its next minor version may change it.
"""

PROCRASTINATE_STATUS = cast(procrastinate_jobs.c.status, Text)
"""The status of a Procrastinate job, as text.

PostgreSQL does not compare Procrastinate's enum type with the text of a parameter.
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class JobCandidate:
    """A submitted job that a repair may concern, with the key by which such submitted jobs are read."""

    submitted_at: datetime
    """When it was submitted."""

    job_id: UUID
    """Its ID."""

    @property
    def description(self) -> str:
        """What a log line calls it."""
        return f"submitted job {self.job_id}"


@dataclass(frozen=True, slots=True, kw_only=True)
class UnusedPermit:
    """A permit that no run uses, and that keeps nothing for its submitted job either."""

    job_id: UUID
    """The submitted job's ID, which is also the key by which the permits are read."""

    @property
    def description(self) -> str:
        """What a log line calls it."""
        return f"permit of the submitted job {self.job_id}"


@dataclass(frozen=True, slots=True, kw_only=True)
class LostWakeUp:
    """A pending wake-up whose time has passed and whose Procrastinate job will not run any more."""

    tenant: str
    """Its tenant, which is also the key by which the wake-ups are read."""

    procrastinate_job_id: int
    """The Procrastinate job that it names."""

    @property
    def description(self) -> str:
        """What a log line calls it."""
        return f"wake-up of the tenant {self.tenant}"


def make_interrupted_condition(procrastinate_job_id: int) -> ColumnElement[bool]:
    """Return the condition for a submitted job whose run in the given stalled Procrastinate job was interrupted.

    Args:
        procrastinate_job_id: The stalled Procrastinate job.

    Returns:
        The condition on a job record. It is false once a yield, an ending or another rescue has taken the permit
        away, or the Procrastinate job has finished.
    """
    return and_(
        job_records.c.status.in_(UNFINISHED_STATUSES),
        exists().where(
            permits.c.job_id == job_records.c.id,
            permits.c.procrastinate_job_id == procrastinate_job_id,
            procrastinate_jobs.c.id == permits.c.procrastinate_job_id,
            PROCRASTINATE_STATUS == Status.DOING.value,
        ),
    )


def make_lost_condition() -> ColumnElement[bool]:
    """Return the condition for an unfinished submitted job that nothing will run.

    Returns:
        The condition on a job record: no entry, and no permit whose Procrastinate job waits or runs.
    """
    return and_(
        job_records.c.status.in_(UNFINISHED_STATUSES),
        ~exists().where(waiting_entries.c.job_id == job_records.c.id),
        ~exists().where(
            permits.c.job_id == job_records.c.id, make_live_procrastinate_job_condition(permits.c.procrastinate_job_id)
        ),
    )


def make_failed_run_condition() -> ColumnElement[bool]:
    """Return the condition for a submitted job whose permit names a Procrastinate job that ended with an error.

    Returns:
        The condition on a job record. It is false for a Procrastinate job that was aborted or has succeeded, for one
        that is gone, and without a permit.
    """
    return exists().where(
        permits.c.job_id == job_records.c.id,
        procrastinate_jobs.c.id == permits.c.procrastinate_job_id,
        PROCRASTINATE_STATUS == Status.FAILED.value,
    )


def make_unused_permit_condition() -> ColumnElement[bool]:
    """Return the condition for a submitted job that has ended or waits for a dispatch, with a permit that no run uses.

    Returns:
        The condition on a job record.
    """
    return and_(
        make_permit_unneeded_condition(),
        exists().where(
            permits.c.job_id == job_records.c.id,
            ~make_live_procrastinate_job_condition(permits.c.procrastinate_job_id),
        ),
    )


def make_limit_condition(settings: JobSchedulerSettings) -> ColumnElement[bool]:
    """Return the condition for a pending submitted job that has reached a limit of the recovery task.

    Args:
        settings: The settings, for the two limits.

    Returns:
        The condition on a job record: too many rescues, or a latency-sensitive one that waits for too long.
    """
    return and_(
        # So that the query can use the index on the unfinished ones
        job_records.c.status.in_(UNFINISHED_STATUSES),
        job_records.c.status == JobStatus.PENDING,
        or_(job_records.c.rescues_count >= settings.job_max_rescues, make_overdue_condition(settings)),
    )


def make_overdue_condition(settings: JobSchedulerSettings) -> ColumnElement[bool]:
    """Return the condition for a latency-sensitive submitted job whose waiting time is over.

    Args:
        settings: The settings, for the waiting time limit.

    Returns:
        The condition on a job record. It does not look at the status.
    """
    return and_(
        job_records.c.kind == JobKind.LATENCY_SENSITIVE,
        DATABASE_TIME - job_records.c.submitted_at > timedelta(seconds=settings.latency_sensitive_job_max_wait_seconds),
    )


async def read_job_candidates(
    session: AsyncSession, condition: ColumnElement[bool], *, last_candidate: JobCandidate | None, max_count: int
) -> Sequence[JobCandidate]:
    """Read the next submitted jobs that meet a condition, the oldest submit first.

    Args:
        session: The session to read on.
        condition: The condition on the job records, with the one of the index on the unfinished ones.
        last_candidate: The last one that was read before. None begins with the first one.
        max_count: How many are read at most.

    Returns:
        The submitted jobs. None are left when it is empty.
    """
    query = (
        select(job_records.c.submitted_at, job_records.c.id.label("job_id"))
        .where(condition)
        .order_by(job_records.c.submitted_at, job_records.c.id)
        .limit(max_count)
    )
    if last_candidate is not None:
        query = query.where(
            tuple_(job_records.c.submitted_at, job_records.c.id)
            > tuple_(last_candidate.submitted_at, last_candidate.job_id)
        )
    return [JobCandidate(submitted_at=row.submitted_at, job_id=row.job_id) for row in await session.execute(query)]


async def read_unused_permits(
    session: AsyncSession, last_permit: UnusedPermit | None, max_count: int
) -> Sequence[UnusedPermit]:
    """Read the next permits that no run uses, of submitted jobs that have ended or wait for a dispatch.

    Args:
        session: The session to read on.
        last_permit: The last one that was read before. None begins with the first one.
        max_count: How many are read at most.

    Returns:
        The permits. None are left when it is empty.
    """
    query = (
        select(permits.c.job_id)
        .join(job_records, job_records.c.id == permits.c.job_id)
        .where(
            make_permit_unneeded_condition(),
            ~make_live_procrastinate_job_condition(permits.c.procrastinate_job_id),
        )
        .order_by(permits.c.job_id)
        .limit(max_count)
    )
    if last_permit is not None:
        query = query.where(permits.c.job_id > last_permit.job_id)
    return [UnusedPermit(job_id=job_id) for job_id in await session.scalars(query)]


async def read_lost_wake_ups(
    session: AsyncSession, last_wake_up: LostWakeUp | None, max_count: int
) -> Sequence[LostWakeUp]:
    """Read the next pending wake-ups whose time has passed and whose Procrastinate job neither waits nor runs.

    Args:
        session: The session to read on.
        last_wake_up: The last one that was read before. None begins with the first one.
        max_count: How many are read at most.

    Returns:
        The wake-ups. None are left when it is empty.
    """
    query = (
        select(wake_ups.c.tenant, wake_ups.c.procrastinate_job_id)
        .where(
            wake_ups.c.due_at <= DATABASE_TIME, ~make_live_procrastinate_job_condition(wake_ups.c.procrastinate_job_id)
        )
        .order_by(wake_ups.c.tenant)
        .limit(max_count)
    )
    if last_wake_up is not None:
        query = query.where(wake_ups.c.tenant > last_wake_up.tenant)
    return [
        LostWakeUp(tenant=row.tenant, procrastinate_job_id=row.procrastinate_job_id)
        for row in await session.execute(query)
    ]


async def lock_running_procrastinate_job(session: AsyncSession, procrastinate_job_id: int) -> bool:
    """Lock a Procrastinate job until the transaction ends, if it still has the status `doing`.

    Args:
        session: The session of the transaction.
        procrastinate_job_id: The Procrastinate job.

    Returns:
        Whether it still has that status. If not, its worker has finished it meanwhile.
    """
    locked_job_id = await session.scalar(
        select(procrastinate_jobs.c.id)
        .where(procrastinate_jobs.c.id == procrastinate_job_id, PROCRASTINATE_STATUS == Status.DOING.value)
        .with_for_update()
    )
    return locked_job_id is not None


def make_permit_unneeded_condition() -> ColumnElement[bool]:
    """Return the condition that a submitted job has ended, or has an entry, whose dispatch brings a new permit."""
    return or_(
        job_records.c.status.not_in(UNFINISHED_STATUSES),
        exists().where(waiting_entries.c.job_id == job_records.c.id),
    )


def make_live_procrastinate_job_condition(
    id_column: ColumnElement[int] | ColumnElement[int | None],
) -> ColumnElement[bool]:
    """Return the condition that the Procrastinate job with the ID in a column waits or runs."""
    return exists().where(
        procrastinate_jobs.c.id == id_column,
        PROCRASTINATE_STATUS.in_((Status.TODO.value, Status.DOING.value)),
    )
