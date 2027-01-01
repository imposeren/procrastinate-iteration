"""The writes of a run: its begin, its checkpoints, and its yield or ending.

Each write is one transaction, which locks the job record and then looks for the permit of the run. Without that permit
it writes nothing, since another Procrastinate job has the submitted job now. The last part of each write is the
publishing hook of a watched submitted job, and a commit step comes before the state is saved.

Docs: architecture/jobs/locks.md#holder-and-fencing-token
Docs: architecture/jobs/loop.md#checkpoints-and-the-slice
Docs: architecture/jobs/loop.md#yields
Docs: architecture/jobs/loop.md#the-commit-step
Docs: architecture/jobs/retries-and-limits.md#the-running-time-limit
Docs: architecture/jobs/observability.md#progress
Docs: architecture/jobs/observability.md#the-end-cause
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Self, assert_never
from uuid import UUID

from sqlalchemy import ColumnElement, Row, and_, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from procrastinate_iteration._internal.dispatch.waiting_list import add_entry, ensure_wake_up
from procrastinate_iteration._internal.host_app_calls.change_publisher import ChangedJob, ChangePublisher, HookAttempt
from procrastinate_iteration._internal.host_app_calls.host_code import CommitStepCall
from procrastinate_iteration._internal.host_app_calls.usage_guard_calls import UsageGuardWait
from procrastinate_iteration._internal.job_definitions.registry import JobDefinitionRegistry, RegisteredJobDefinition
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter
from procrastinate_iteration._internal.storage.database import JobDatabase
from procrastinate_iteration._internal.storage.job_records import (
    LockedJobRecord,
    get_terminal_status,
    make_done_work,
    make_ending_values,
    make_last_error,
    update_job_record,
)
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME, job_records, permits
from procrastinate_iteration.definitions import JobKind
from procrastinate_iteration.job_context import RunningJobContext
from procrastinate_iteration.submitted_jobs import (
    DoneWork,
    EndCause,
    JobEnding,
    JobStatus,
    LastError,
    LimitName,
    PendingReason,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class RunPermit:
    """The permit under which a Procrastinate job runs, which every write of the run names."""

    job_id: UUID
    """The submitted job's ID."""

    procrastinate_job_id: int
    """The Procrastinate job that holds the permit."""

    fencing_token: int
    """The number of the permit, which each dispatch and each rescue of the submitted job raises."""

    async def is_held(self, session: AsyncSession) -> bool:
        """Return whether the permit is still there.

        The caller has locked the job record, so the answer stays true.
        """
        return await session.scalar(select(permits.c.job_id).where(self.make_condition())) is not None

    async def delete(self, session: AsyncSession) -> bool:
        """Give the permit back, and return whether it was still there."""
        return (
            await session.scalar(delete(permits).where(self.make_condition()).returning(permits.c.job_id)) is not None
        )

    def make_condition(self) -> ColumnElement[bool]:
        """Return the condition for the row of the permit.

        After a rescue or another dispatch, no row meets it.
        """
        return and_(
            permits.c.job_id == self.job_id,
            permits.c.procrastinate_job_id == self.procrastinate_job_id,
            permits.c.fencing_token == self.fencing_token,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SavedState:
    """A state in its stored form, with what is counted up to it."""

    stored_values: Mapping[str, object]
    """The state's JSON values."""

    finished_iterations_count: int
    """The job iterations that led to the state."""

    done_work: DoneWork | None
    """The done work that the job definition gave for the state."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RunProgress:
    """What each write after the begin saves of a submitted job.

    These are whole values and no differences. So a write also puts right what an earlier one with an unknown result
    left, such as a checkpoint whose connection broke during the commit.
    """

    saved_state: SavedState
    """The state from which the submitted job goes on."""

    last_error: LastError | None
    """The last error that the submitted job met, or None when it met none."""

    # The counters, in the order of the columns
    external_calls_count: int
    """The recorded calls to external services, over all runs."""

    temporary_errors_count: int
    """The temporary and unexpected errors in a row since the last finished job iteration."""

    runs_without_progress_count: int
    """The Procrastinate jobs in a row that finished no job iteration."""

    running_time_seconds: float
    """The time in which workers ran the submitted job, over all runs."""


@dataclass(frozen=True, slots=True, kw_only=True)
class StartedRun:
    """What the begin of a run found in the job record, and what it made of it."""

    permit: RunPermit
    """The permit of the run."""

    job_definition_name: str
    """The registered name of the job definition."""

    tenant: str
    """The tenant that the submit named."""

    kind: JobKind
    """The kind of the submitted job."""

    is_watched: bool
    """Whether the publishing hook hears of the submitted job."""

    request_id: str | None
    """The request ID that the submit kept, if any."""

    stored_input: Mapping[str, object]
    """The input's JSON values."""

    progress: RunProgress
    """What the runs before this one saved."""

    procrastinate_jobs_count: int
    """The Procrastinate jobs that the submitted job has had, this one included."""

    registered_definition: RegisteredJobDefinition | None
    """The job definition, or None when this process does not know its name.

    After None, the begin has written nothing.
    """

    ending: JobEnding | None
    """The ending that the begin wrote, for a state of another version or a reached running time limit.

    None when the job iterations can run.
    """

    hook_error: Exception | None = None
    """The logged error of the publishing hook, if it has undone the begin.

    No job iteration may run then. The job record still has the status from before the begin, and the permit is still
    there.
    """

    @classmethod
    async def read(
        cls, session: AsyncSession, job_id: UUID, *, procrastinate_job_id: int, registry: JobDefinitionRegistry
    ) -> Self | None:
        """Lock the job record and read what a run begins with.

        Args:
            session: The session of the transaction of the begin.
            job_id: The submitted job's ID.
            procrastinate_job_id: The Procrastinate job that begins.
            registry: The job definitions of this process.

        Returns:
            The run, or None when no permit names this Procrastinate job.
        """
        await LockedJobRecord.lock(session, job_id)
        # A statement of its own, after the wait for the row: it sees what the holder of the lock has written.
        row = (
            await session.execute(
                select(permits.c.fencing_token.label("permit_fencing_token"), job_records)
                .join(job_records, job_records.c.id == permits.c.job_id)
                .where(permits.c.job_id == job_id, permits.c.procrastinate_job_id == procrastinate_job_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return cls.from_row(
            row,
            permit=RunPermit(
                job_id=job_id, procrastinate_job_id=procrastinate_job_id, fencing_token=row.permit_fencing_token
            ),
            registered_definition=registry.find_by_name(row.job_definition_name),
        )

    @property
    def job_id(self) -> UUID:
        """The submitted job's ID."""
        return self.permit.job_id

    @property
    def changed_job(self) -> ChangedJob:
        """The submitted job, for the publishing hook."""
        return ChangedJob(
            job_id=self.job_id,
            job_definition_name=self.job_definition_name,
            tenant=self.tenant,
            is_watched=self.is_watched,
        )

    @property
    def running_job_context(self) -> RunningJobContext:
        """The submitted job, for the host app's logging."""
        return RunningJobContext(
            tenant=self.tenant,
            job_id=self.job_id,
            job_definition_name=self.job_definition_name,
            request_id=self.request_id,
        )

    @classmethod
    def from_row(
        cls, row: Row[*tuple[Any, ...]], *, permit: RunPermit, registered_definition: RegisteredJobDefinition | None
    ) -> Self:
        """Make what the loop needs from the row of a job record."""
        return cls(
            permit=permit,
            job_definition_name=row.job_definition_name,
            tenant=row.tenant,
            kind=JobKind(row.kind),
            is_watched=row.is_watched,
            request_id=row.request_id,
            stored_input=row.job_input,
            progress=RunProgress(
                saved_state=SavedState(
                    stored_values=row.saved_state,
                    finished_iterations_count=row.finished_iterations_count,
                    done_work=make_done_work(row),
                ),
                external_calls_count=row.external_calls_count,
                temporary_errors_count=row.temporary_errors_count,
                runs_without_progress_count=row.runs_without_progress_count,
                running_time_seconds=row.running_time_seconds,
                last_error=make_last_error(row),
            ),
            procrastinate_jobs_count=row.procrastinate_jobs_count + 1,
            registered_definition=registered_definition,
            ending=None if registered_definition is None else cls.decide_ending_at_begin(row, registered_definition),
        )

    @staticmethod
    def decide_ending_at_begin(
        row: Row[*tuple[Any, ...]], registered_definition: RegisteredJobDefinition
    ) -> JobEnding | None:
        """Return why a submitted job may not run its next job iteration, or None when it may."""
        definition = registered_definition.definition
        if definition.state_version != row.state_version:
            return JobEnding(cause=EndCause.SAVED_STATE_VERSION, saved_state_version=row.state_version)
        if row.running_time_seconds >= definition.running_time_limit_seconds:
            return JobEnding(cause=EndCause.LIMIT, limit_name=LimitName.RUNNING_TIME)
        return None


class RunWriter:
    """Makes the writes of the runs, each in a transaction of its own."""

    def __init__(
        self, job_database: JobDatabase, job_writer: ProcrastinateJobWriter, change_publisher: ChangePublisher
    ) -> None:
        """Take what the writes need of the job scheduler.

        Args:
            job_database: Opens the transactions.
            job_writer: Defers the wake-up of a yield that has to wait.
            change_publisher: Tells the host app of each write of a watched submitted job.
        """
        self.job_database = job_database
        self.job_writer = job_writer
        self.change_publisher = change_publisher

    async def write_begin(
        self,
        job_id: UUID,
        *,
        procrastinate_job_id: int,
        registry: JobDefinitionRegistry,
        set_context: Callable[[RunningJobContext], None],
    ) -> StartedRun | None:
        """Set a submitted job to running, or end it when it may not run.

        It ends when its state has another version than its job definition gives, or when workers have run it for as
        long as its job definition allows.

        For a job definition that the registry does not know, it writes nothing, and the permit stays for the recovery
        task. After an error of the publishing hook it writes nothing either, except an ending, which is written again
        without the hook.

        Args:
            job_id: The submitted job's ID.
            procrastinate_job_id: The Procrastinate job that begins.
            registry: The job definitions of this process.
            set_context: Takes the context of the running job, before the publishing hook is called.

        Returns:
            What the job record held, or None when no permit names this Procrastinate job.
        """

        async def write(hook_attempt: HookAttempt) -> StartedRun | None:
            started_run = None
            try:
                async with self.job_database.begin_transaction() as session:
                    started_run = await StartedRun.read(
                        session, job_id, procrastinate_job_id=procrastinate_job_id, registry=registry
                    )
                    if started_run is None:
                        return None
                    set_context(started_run.running_job_context)
                    if started_run.registered_definition is None:
                        return started_run
                    if started_run.ending is None:
                        begin_values = {
                            "status": JobStatus.RUNNING,
                            "pending_reason": None,
                            "usage_guard_reason": None,
                        }
                    else:
                        await started_run.permit.delete(session)
                        begin_values = make_ending_values(started_run.ending)
                    await update_job_record(session, job_id, begin_values | self.make_run_count_values(started_run))
                    await hook_attempt.publish(session, started_run.changed_job)
            except Exception as error:
                hook_attempt.record_commit_error(error)
                # An ending has to be saved, so its error goes to `write_in_any_case`, which writes it again without the
                # hook. A begin that the hook has undone is not written again: the loop gets the error with the run.
                if hook_attempt.hook_error is None or started_run is None or started_run.ending is not None:
                    raise
                hook_attempt.log_failure()
                return replace(started_run, hook_error=hook_attempt.hook_error)
            return started_run

        return await self.change_publisher.write_in_any_case(write)

    async def write_checkpoint(
        self, started_run: StartedRun, progress: RunProgress, *, commit_step: CommitStepCall | None
    ) -> bool:
        """Save the progress of a run that goes on.

        Args:
            started_run: The run.
            progress: What to save.
            commit_step: Runs in the transaction before the progress is saved.

        Returns:
            Whether the permit was still there. If not, nothing was written, and the commit step did not run.

        Raises:
            PublishingHookError: The publishing hook failed, and nothing was written.
            Exception: The commit step or the database failed, and nothing was written. When the connection broke
                during the commit, the write may have happened, which `has_saved_checkpoint` tells.
        """
        permit = started_run.permit

        async def write(hook_attempt: HookAttempt) -> bool:
            async with self.job_database.begin_transaction() as session:
                await LockedJobRecord.lock(session, permit.job_id)
                if not await permit.is_held(session):
                    return False
                if commit_step is not None:
                    await commit_step.run(session)
                await update_job_record(session, permit.job_id, self.make_progress_values(progress))
                await hook_attempt.publish(session, started_run.changed_job)
                return True

        return await self.change_publisher.write_or_give_up(write)

    async def has_saved_checkpoint(self, started_run: StartedRun, progress: RunProgress) -> bool:
        """Read whether a checkpoint was committed whose write raised an error.

        Args:
            started_run: The run.
            progress: What the checkpoint saves, with at least one more finished job iteration than the one before it.

        Returns:
            Whether the progress is saved and the run still has its permit.
        """
        permit = started_run.permit
        async with self.job_database.begin_transaction() as session:
            # The lock waits for a transaction that the server may still be ending.
            await LockedJobRecord.lock(session, permit.job_id)
            return await session.scalar(
                select(job_records.c.finished_iterations_count).where(job_records.c.id == permit.job_id)
            ) == progress.saved_state.finished_iterations_count and await permit.is_held(session)

    async def write_yield(
        self,
        started_run: StartedRun,
        progress: RunProgress,
        *,
        wait: timedelta | UsageGuardWait | None,
    ) -> bool:
        """Save the progress, give the permit back and put the submitted job on its tenant's waiting list.

        After an error of the publishing hook, the same write is made again without the hook.

        Args:
            started_run: The run that ends.
            progress: What to save.
            wait: What the submitted job waits for. A `timedelta` is the delay before the next try after an error, and
                one of zero makes the entry due at once. None is no wait, and nothing is known yet of what comes next.
                An entry that is due at once gets no wake-up.

        Returns:
            Whether the permit was still there. If not, nothing was written.

        Raises:
            Exception: The database failed, and nothing was written. When the connection broke during the commit, the
                write may have happened.
        """
        job_id = started_run.job_id
        # The time at which the entry is due: an expression on the database's clock, or else a delay after the yield
        due_at_expression: ColumnElement[datetime] | None = None
        delay = timedelta()
        match wait:
            case None:
                pending_reason, usage_guard_reason = None, None
            case timedelta():
                pending_reason, usage_guard_reason = PendingReason.RETRY_TIME, None
                delay = wait
            case UsageGuardWait():
                pending_reason, usage_guard_reason = PendingReason.USAGE_GUARD, wait.usage_guard_reason
                due_at_expression = wait.due_at
            case _:
                assert_never(wait)

        async def write(hook_attempt: HookAttempt) -> bool:
            async with self.job_database.begin_transaction() as session:
                await LockedJobRecord.lock(session, job_id)
                if not await started_run.permit.delete(session):
                    return False
                yielded_at = await update_job_record(
                    session,
                    job_id,
                    self.make_progress_values(progress)
                    | self.make_run_count_values(started_run)
                    | {
                        "status": JobStatus.PENDING,
                        "pending_reason": pending_reason,
                        "usage_guard_reason": usage_guard_reason,
                    },
                )
                if due_at_expression is None:
                    due_at = yielded_at + delay
                else:
                    # Read as a value, to compare it with the time of the yield, and so that the entry and the wake-up
                    # get the same time
                    due_at = (await session.execute(select(due_at_expression))).scalar_one()
                await add_entry(
                    session,
                    job_id=job_id,
                    tenant=started_run.tenant,
                    kind=started_run.kind,
                    entered_at=yielded_at,
                    due_at=due_at,
                )
                if due_at > yielded_at:
                    await ensure_wake_up(session, self.job_writer, tenant=started_run.tenant, due_at=due_at)
                await hook_attempt.publish(session, started_run.changed_job)
                return True

        return await self.change_publisher.write_in_any_case(write)

    async def write_ending(
        self, started_run: StartedRun, progress: RunProgress, ending: JobEnding, *, commit_step: CommitStepCall | None
    ) -> bool:
        """Save the progress, give the permit back and set the terminal status with the end cause.

        After an error of the publishing hook, the same write is made again without the hook.

        Args:
            started_run: The run that ends.
            progress: What to save, the last error among it.
            ending: The end cause with what it carries, except the last error.
            commit_step: Runs in the transaction before the progress is saved, and again when the write is made again.

        Returns:
            Whether the permit was still there. If not, nothing was written, and the commit step did not run.

        Raises:
            Exception: The commit step or the database failed, and nothing was written. When the connection broke
                during the commit, the write may have happened, which `has_saved_ending` tells.
        """
        permit = started_run.permit

        async def write(hook_attempt: HookAttempt) -> bool:
            async with self.job_database.begin_transaction() as session:
                await LockedJobRecord.lock(session, permit.job_id)
                if not await permit.is_held(session):
                    return False
                if commit_step is not None:
                    await commit_step.run(session)
                # After the step, so one that commits by mistake leaves the permit for the yield
                await permit.delete(session)
                await update_job_record(
                    session,
                    permit.job_id,
                    self.make_progress_values(progress)
                    | self.make_run_count_values(started_run)
                    | make_ending_values(ending),
                )
                await hook_attempt.publish(session, started_run.changed_job)
                return True

        return await self.change_publisher.write_in_any_case(write)

    async def has_saved_ending(self, started_run: StartedRun, ending: JobEnding) -> bool:
        """Read whether an ending was committed whose write raised an error.

        Args:
            started_run: The run.
            ending: The ending.

        Returns:
            Whether the job record has the terminal status, and no other run has had the submitted job since.
        """
        permit = started_run.permit
        async with self.job_database.begin_transaction() as session:
            # The lock waits for a transaction that the server may still be ending.
            await LockedJobRecord.lock(session, permit.job_id)
            return (
                await session.scalar(
                    select(job_records.c.id).where(
                        job_records.c.id == permit.job_id,
                        job_records.c.fencing_token == permit.fencing_token,
                        job_records.c.status == get_terminal_status(ending.cause),
                    )
                )
                is not None
            )

    @staticmethod
    def make_run_count_values(started_run: StartedRun) -> dict[str, object]:
        """Return the column of the count of Procrastinate jobs, by its name.

        A yield and an ending write it again, since an error of the publishing hook may have undone the begin.
        """
        return {"procrastinate_jobs_count": started_run.procrastinate_jobs_count}

    @staticmethod
    def make_progress_values(progress: RunProgress) -> dict[str, object]:
        """Return the columns of the state, the progress summary and the counters, by their names."""
        saved_state = progress.saved_state
        done_work = saved_state.done_work
        last_error = progress.last_error
        return {
            "saved_state": saved_state.stored_values,
            "finished_iterations_count": saved_state.finished_iterations_count,
            "last_checkpoint_at": DATABASE_TIME,
            "done_count": None if done_work is None else done_work.done_count,
            "total_count": None if done_work is None else done_work.total_count,
            "external_calls_count": progress.external_calls_count,
            "temporary_errors_count": progress.temporary_errors_count,
            "runs_without_progress_count": progress.runs_without_progress_count,
            "running_time_seconds": progress.running_time_seconds,
            "last_error_kind": None if last_error is None else last_error.kind,
            "last_error_outcome": None if last_error is None else last_error.outcome,
        }
