"""The writes of the recovery task.

Each row is repaired in a transaction of its own.

Each repair of a submitted job locks the job record first and looks again whether the submitted job still needs it. So
two runs of the recovery task at the same time repair it once, and one that a worker has begun meanwhile is left alone.
A job record that another transaction has locked raises a `JobRecordInUseError`, and nothing is written.

The two other writes concern no job record. `finish_stalled_procrastinate_job` locks the Procrastinate job and looks
again at its status. `replace_lost_wake_up` deletes the wake-up only while it names the same Procrastinate job.

Docs: architecture/jobs/recovery.md#the-recovery-task
Docs: architecture/jobs/recovery.md#stalled-procrastinate-jobs
Docs: architecture/jobs/locks.md#holder-and-fencing-token
Docs: architecture/jobs/retries-and-limits.md#limits-on-a-submitted-job
Docs: architecture/jobs/fairness.md#latency-sensitive-work-that-waits-too-long
Docs: architecture/jobs/observability.md#progress
"""

from dataclasses import dataclass
from typing import Any, Self
from uuid import UUID

from procrastinate.jobs import Status
from sqlalchemy import ColumnElement, Row, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from procrastinate_iteration._internal.dispatch.waiting_list import add_entry, delete_wake_up, ensure_next_wake_up
from procrastinate_iteration._internal.host_app_calls.change_publisher import ChangedJob, ChangePublisher, HookAttempt
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter
from procrastinate_iteration._internal.storage.database import JobDatabase
from procrastinate_iteration._internal.storage.job_records import (
    LockedJobRecord,
    make_ending_values,
    make_last_error,
    update_job_record,
)
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME, job_records, permits, waiting_entries
from procrastinate_iteration.definitions import JobKind
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.submitted_jobs import (
    EndCause,
    JobEnding,
    JobStatus,
    LastError,
    LastErrorKind,
    LimitName,
    PendingReason,
)

from .recovery_queries import (
    LostWakeUp,
    lock_running_procrastinate_job,
    make_failed_run_condition,
    make_interrupted_condition,
    make_limit_condition,
    make_lost_condition,
    make_overdue_condition,
    make_unused_permit_condition,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class RepairedJob:
    """A submitted job that a repair has changed, with what the log lines say of it."""

    changed_job: ChangedJob
    """The submitted job."""

    rescues_count: int
    """Its rescues, the one of this repair included."""

    external_calls_count: int
    """The recorded calls to external services, over all runs."""

    last_error: LastError | None
    """The last error that it met, or None when it met none."""

    ending: JobEnding | None
    """The ending that the repair wrote, or None when the submitted job goes on."""

    @classmethod
    def from_row(
        cls, row: Row[*tuple[Any, ...]], *, rescues_count: int, last_error: LastError | None, ending: JobEnding | None
    ) -> Self:
        """Make it from the row that the repair has read under the lock on the job record.

        Args:
            row: The row, with the values from before the repair.
            rescues_count: As in the class.
            last_error: As in the class.
            ending: As in the class.

        Returns:
            The submitted job.
        """
        return cls(
            changed_job=ChangedJob(
                job_id=row.id,
                job_definition_name=row.job_definition_name,
                tenant=row.tenant,
                is_watched=row.is_watched,
            ),
            rescues_count=rescues_count,
            external_calls_count=row.external_calls_count,
            last_error=last_error,
            ending=ending,
        )


class RecoveryWriter:
    """The writer of the recovery task's repairs."""

    def __init__(
        self,
        *,
        job_database: JobDatabase,
        job_writer: ProcrastinateJobWriter,
        change_publisher: ChangePublisher,
        settings: JobSchedulerSettings,
    ) -> None:
        """Take what the writes need of the job scheduler.

        Args:
            job_database: Opens the transactions.
            job_writer: Defers the Procrastinate jobs, and finishes the stalled ones.
            change_publisher: Tells the host app of each write of a watched submitted job. Its hook gets
                `recovery_publishing_hook_timeout_seconds` here when it has more than that.
            settings: The settings, for the limits and the time of the publishing hook.
        """
        self.job_database = job_database
        self.job_writer = job_writer
        # So that the write without the hook still fits into the time of the recovery task
        self.change_publisher = change_publisher.make_limited_publisher(
            max_timeout_seconds=settings.recovery_publishing_hook_timeout_seconds
        )
        self.settings = settings

    async def rescue(self, job_id: UUID, *, procrastinate_job_id: int) -> RepairedJob | None:
        """Give a submitted job whose worker was killed a new Procrastinate job, or end it at the limit on rescues.

        The new Procrastinate job takes the permit over, with a higher fencing token. The state and the other counters
        stay as the last checkpoint saved them.

        Args:
            job_id: The submitted job's ID.
            procrastinate_job_id: The stalled Procrastinate job.

        Returns:
            The submitted job, or None when no permit names the stalled Procrastinate job any more. Nothing was
            written then.

        Raises:
            JobRecordInUseError: Another transaction has locked the job record. The stalled Procrastinate job may then
                not be finished, or the next run could not find the submitted job to rescue.
        """

        async def write(hook_attempt: HookAttempt) -> RepairedJob | None:
            async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
                row = await self.lock_and_read_job(session, job_id, make_interrupted_condition(procrastinate_job_id))
                if row is None:
                    return None
                rescues_count = row.rescues_count + 1
                ending = None
                if self.has_reached_rescues_limit(rescues_count):
                    ending = JobEnding(cause=EndCause.LIMIT, limit_name=LimitName.RESCUES)
                    await self.delete_permit(session, job_id)
                    status_values = make_ending_values(ending)
                else:
                    fencing_token = row.fencing_token + 1
                    new_procrastinate_job_id = await self.job_writer.defer_submitted_job(
                        session, job_id=job_id, queue=row.queue
                    )
                    await session.execute(
                        update(permits)
                        .where(permits.c.job_id == job_id)
                        .values(procrastinate_job_id=new_procrastinate_job_id, fencing_token=fencing_token)
                    )
                    status_values = {
                        "status": JobStatus.PENDING,
                        "pending_reason": PendingReason.WORKER_SLOT,
                        "usage_guard_reason": None,
                        "fencing_token": fencing_token,
                    }
                await update_job_record(session, job_id, status_values | {"rescues_count": rescues_count})
                repaired_job = RepairedJob.from_row(
                    row, rescues_count=rescues_count, last_error=make_last_error(row), ending=ending
                )
                await hook_attempt.publish(session, repaired_job.changed_job)
                return repaired_job

        return await self.change_publisher.write_in_any_case(write)

    async def finish_stalled_procrastinate_job(self, procrastinate_job_id: int) -> None:
        """Mark a stalled Procrastinate job as failed, unless a stale worker has finished it meanwhile.

        Args:
            procrastinate_job_id: The Procrastinate job.
        """
        async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
            if await lock_running_procrastinate_job(session, procrastinate_job_id):
                await self.job_writer.finish_job(session, procrastinate_job_id, status=Status.FAILED)

    async def replace_lost_wake_up(self, lost_wake_up: LostWakeUp) -> None:
        """Forget a wake-up that will not run, and make sure of one for the tenant's next entry with a later time.

        Args:
            lost_wake_up: The wake-up. An entry whose time has come is left to the dispatcher.
        """
        async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
            await delete_wake_up(
                session, tenant=lost_wake_up.tenant, procrastinate_job_id=lost_wake_up.procrastinate_job_id
            )
            deleted_at = (await session.execute(select(DATABASE_TIME))).scalar_one()
            await ensure_next_wake_up(session, self.job_writer, tenant=lost_wake_up.tenant, dispatch_cutoff=deleted_at)

    async def put_back(self, job_id: UUID) -> RepairedJob | None:
        """Put a submitted job that nothing will run on its tenant's waiting list, due at once, or end it at a limit.

        A run that ended with an error counts as one without progress, and its error becomes the last one. No other
        counter changes. The limit on such runs comes before the waiting time limit.

        Args:
            job_id: The submitted job's ID.

        Returns:
            The submitted job, or None when it does not need the repair any more. Nothing was written then.

        Raises:
            JobRecordInUseError: Another transaction has locked the job record.
        """

        async def write(hook_attempt: HookAttempt) -> RepairedJob | None:
            async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
                row = await self.lock_and_read_job(session, job_id, make_lost_condition())
                if row is None:
                    return None
                await self.delete_permit(session, job_id)
                last_error = make_last_error(row)
                job_record_values: dict[str, object] = {}
                limit_name = None
                if row.has_failed_run:
                    # Also right for a run that made progress, since a checkpoint of it has set the count to 0 before
                    runs_without_progress_count = row.runs_without_progress_count + 1
                    last_error = LastError(kind=LastErrorKind.UNEXPECTED, outcome=None)
                    job_record_values = {
                        "runs_without_progress_count": runs_without_progress_count,
                        "last_error_kind": last_error.kind,
                        "last_error_outcome": last_error.outcome,
                    }
                    if runs_without_progress_count >= self.settings.job_max_runs_without_progress:
                        limit_name = LimitName.RUNS_WITHOUT_PROGRESS
                if limit_name is None and await self.is_overdue(session, job_id):
                    limit_name = LimitName.WAITING_TIME
                if limit_name is None:
                    ending = None
                    job_record_values |= {
                        "status": JobStatus.PENDING,
                        "pending_reason": None,
                        "usage_guard_reason": None,
                    }
                else:
                    ending = JobEnding(cause=EndCause.LIMIT, limit_name=limit_name)
                    job_record_values |= make_ending_values(ending)
                written_at = await update_job_record(session, job_id, job_record_values)
                if ending is None:
                    await add_entry(
                        session,
                        job_id=job_id,
                        tenant=row.tenant,
                        kind=JobKind(row.kind),
                        entered_at=written_at,
                        due_at=written_at,
                    )
                repaired_job = RepairedJob.from_row(
                    row, rescues_count=row.rescues_count, last_error=last_error, ending=ending
                )
                await hook_attempt.publish(session, repaired_job.changed_job)
                return repaired_job

        return await self.change_publisher.write_in_any_case(write)

    async def release_unused_permit(self, job_id: UUID) -> bool:
        """Delete a permit that no run uses, of a submitted job that has ended or waits for a dispatch.

        Its entry on the waiting list, if it has one, stays.

        Args:
            job_id: The submitted job's ID.

        Returns:
            Whether the permit was still there and is deleted.

        Raises:
            JobRecordInUseError: Another transaction has locked the job record.
        """
        async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
            if await self.lock_and_read_job(session, job_id, make_unused_permit_condition()) is None:
                return False
            await self.delete_permit(session, job_id)
            return True

    async def end_at_limit(self, job_id: UUID) -> RepairedJob | None:
        """End a pending submitted job that has reached the limit on rescues or its waiting time limit.

        Its entry and its permit go. A Procrastinate job that waits for a worker slot finds no permit then, and ends
        without doing anything.

        Args:
            job_id: The submitted job's ID.

        Returns:
            The submitted job, or None when it is no longer pending or at a limit. Nothing was written then.

        Raises:
            JobRecordInUseError: Another transaction has locked the job record.
        """

        async def write(hook_attempt: HookAttempt) -> RepairedJob | None:
            async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
                row = await self.lock_and_read_job(session, job_id, make_limit_condition(self.settings))
                if row is None:
                    return None
                ending = JobEnding(
                    cause=EndCause.LIMIT,
                    limit_name=LimitName.RESCUES
                    if self.has_reached_rescues_limit(row.rescues_count)
                    else LimitName.WAITING_TIME,
                )
                await session.execute(delete(waiting_entries).where(waiting_entries.c.job_id == job_id))
                await self.delete_permit(session, job_id)
                await update_job_record(session, job_id, make_ending_values(ending))
                repaired_job = RepairedJob.from_row(
                    row, rescues_count=row.rescues_count, last_error=make_last_error(row), ending=ending
                )
                await hook_attempt.publish(session, repaired_job.changed_job)
                return repaired_job

        return await self.change_publisher.write_in_any_case(write)

    def has_reached_rescues_limit(self, rescues_count: int) -> bool:
        """Return whether a submitted job with this number of rescues ends."""
        return rescues_count >= self.settings.job_max_rescues

    async def is_overdue(self, session: AsyncSession, job_id: UUID) -> bool:
        """Return whether the waiting time of a submitted job is over.

        The caller has locked the job record.
        """
        return (
            await session.scalar(
                select(job_records.c.id).where(job_records.c.id == job_id, make_overdue_condition(self.settings))
            )
            is not None
        )

    @staticmethod
    async def lock_and_read_job(
        session: AsyncSession, job_id: UUID, condition: ColumnElement[bool]
    ) -> Row[*tuple[Any, ...]] | None:
        """Lock a job record and read what a repair needs of it.

        Return None when it does not meet the condition now.
        """
        await LockedJobRecord.lock(session, job_id, should_wait=False)
        # A statement of its own, after the lock: it sees what an earlier holder of the lock has written to all tables.
        return (
            await session.execute(
                select(
                    job_records.c.id,
                    job_records.c.job_definition_name,
                    job_records.c.tenant,
                    job_records.c.is_watched,
                    job_records.c.kind,
                    job_records.c.queue,
                    job_records.c.fencing_token,
                    job_records.c.rescues_count,
                    job_records.c.runs_without_progress_count,
                    make_failed_run_condition().label("has_failed_run"),
                    job_records.c.external_calls_count,
                    job_records.c.last_error_kind,
                    job_records.c.last_error_outcome,
                ).where(job_records.c.id == job_id, condition)
            )
        ).one_or_none()

    @staticmethod
    async def delete_permit(session: AsyncSession, job_id: UUID) -> None:
        """Delete the permit of a submitted job, if it has one.

        The caller has locked the job record.
        """
        await session.execute(delete(permits).where(permits.c.job_id == job_id))
