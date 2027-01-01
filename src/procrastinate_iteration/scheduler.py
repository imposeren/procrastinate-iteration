"""The job scheduler, with which a host app submits, runs and reads its jobs.

A host app is the app that uses this package, not a server.

Docs: architecture/setup.md
Docs: architecture/jobs/interfaces.md
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum, auto
from types import TracebackType
from typing import Any, Self, assert_never
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from ._internal.dispatch.dispatcher import Dispatcher
from ._internal.dispatch.dispatches_after_submits import DispatchesAfterSubmits
from ._internal.dispatch.submit import JobSubmitter
from ._internal.host_app_calls.change_publisher import ChangePublisher
from ._internal.job_definitions.registry import JobDefinitionRegistry
from ._internal.loop.loop import JobRunner
from ._internal.procrastinate_app import ProcrastinateJobWriter
from ._internal.recovery.recovery import RecoveryTask
from ._internal.storage.database import JobDatabase
from ._internal.storage.job_records import read_submitted_job, read_unfinished_watched_jobs
from ._internal.worker.worker import JobWorker
from .definitions import InputT, JobDefinition
from .errors import SetupError
from .publishing import PublishingHook
from .settings import JobSchedulerSettings
from .submitted_jobs import SubmitAnswer, SubmittedJob, Submitter
from .usage_guard import UsageGuard

# What a host app uses. The package itself also imports `get_entered_parts`.
__all__ = ["JobScheduler"]


class _Phase(Enum):
    """Where a job scheduler stands between its making and its end.

    It never goes back.
    """

    NOT_ENTERED = auto()
    ENTERED = auto()
    LEFT = auto()


@dataclass(frozen=True, slots=True, kw_only=True)
class _JobSchedulerParts:
    """The parts of a job scheduler that run its submitted jobs, all on the same database."""

    registry: JobDefinitionRegistry
    """The registered job definitions."""

    job_database: JobDatabase
    """Opens the package's own transactions."""

    job_writer: ProcrastinateJobWriter
    """Defers and finishes the Procrastinate jobs."""

    dispatcher: Dispatcher
    """Dispatches what is due on the waiting lists."""

    job_runner: JobRunner
    """Runs the Procrastinate jobs of the submitted jobs."""


class JobScheduler:
    """The job scheduler of one process.

    Build it, register the job definitions, then enter it once.

    Each process that submits or runs jobs builds one, and registers every job definition in it:

        job_scheduler = JobScheduler(engine, usage_guard=usage_guard, settings=JobSchedulerSettings())
        job_scheduler.register(ImportContacts(crm=crm))
        async with job_scheduler:
            ...

    Leave it before the engine is closed. `submit` and `run_worker` work only between entering and leaving, and
    `register` only before. `read` and `list_unfinished_watched_jobs` work at any time.

    An error of the database reaches the caller as the database's own error, except in the check at the start of
    `run_worker`.
    """

    def __init__(
        self,
        bind: AsyncEngine | AsyncConnection,
        *,
        usage_guard: UsageGuard[Any],
        settings: JobSchedulerSettings,
        database_address: str | None = None,
        publishing_hook: PublishingHook | None = None,
    ) -> None:
        """Take what the host app passes in.

        Args:
            bind: The host app's engine, not in autocommit mode. A test inside an outer transaction passes its open
                connection instead.
            usage_guard: Says whether a call to an external service may go out.
            settings: The settings. `JobSchedulerSettings()` has every default.
            database_address: A `libpq` URI or connection string, as Psycopg takes it, such as
                `postgresql://user@host/database`, and not SQLAlchemy's form with `+psycopg`. Only `run_worker`
                needs it. It may hold a password, so the package never prints it.
            publishing_hook: Hears of each change of a watched submitted job. Without one, nothing is published.

        Raises:
            SetupError: `bind` does not use PostgreSQL with Psycopg 3.
        """
        registry = JobDefinitionRegistry(settings)
        job_database = JobDatabase(bind, lock_wait_timeout_seconds=settings.lock_wait_timeout_seconds)
        job_writer = ProcrastinateJobWriter()
        dispatcher = Dispatcher(
            registry=registry,
            job_database=job_database,
            usage_guard=usage_guard,
            settings=settings,
            job_writer=job_writer,
        )
        change_publisher = ChangePublisher(publishing_hook, timeout_seconds=settings.job_iteration_timeout_seconds)
        self._parts = _JobSchedulerParts(
            registry=registry,
            job_database=job_database,
            job_writer=job_writer,
            dispatcher=dispatcher,
            job_runner=JobRunner(
                registry=registry,
                job_database=job_database,
                dispatcher=dispatcher,
                usage_guard=usage_guard,
                settings=settings,
                job_writer=job_writer,
                change_publisher=change_publisher,
            ),
        )
        self._dispatches_after_submits = DispatchesAfterSubmits(dispatcher)
        self._job_submitter = JobSubmitter(
            registry=registry,
            job_database=job_database,
            usage_guard=usage_guard,
            change_publisher=change_publisher,
            dispatches_after_submits=self._dispatches_after_submits,
            settings=settings,
        )
        self._job_worker = JobWorker(
            database_address=database_address,
            registry=registry,
            job_database=job_database,
            dispatcher=dispatcher,
            job_runner=self._parts.job_runner,
            recovery_task=RecoveryTask(
                job_database=job_database,
                dispatcher=dispatcher,
                job_writer=job_writer,
                change_publisher=change_publisher,
                settings=settings,
            ),
            settings=settings,
        )
        self._phase = _Phase.NOT_ENTERED

    def register(self, definition: JobDefinition[Any, Any]) -> None:
        """Add a job definition before the job scheduler is entered.

        Args:
            definition: The instance that serves every submitted job of this job definition in the process.

        Raises:
            SetupError: The job definition breaks a rule that the docstring of `JobDefinition` gives, its name or its
                class is registered already, or the job scheduler was entered already.
        """
        self._parts.registry.register(definition)

    async def __aenter__(self) -> Self:
        """Start the job scheduler, without a check of the database.

        Returns:
            The job scheduler itself.

        Raises:
            SetupError: The queue of a job definition is not among `JobSchedulerSettings.served_queues`, or the job
                scheduler was entered already.
        """
        if self._phase is not _Phase.NOT_ENTERED:
            raise SetupError("The job scheduler was entered already, and can be entered only once")
        self._parts.registry.check_queues()
        self._parts.registry.close()
        self._phase = _Phase.ENTERED
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Wait a short fixed time for the dispatches after submits, then cancel what is left.

        The recovery task of a worker makes up for a cancelled dispatch.
        """
        self._phase = _Phase.LEFT
        await self._dispatches_after_submits.close()

    async def run_worker(self) -> None:
        """Serve the queues of the settings until SIGTERM or SIGINT.

        Return after a stop, raise for every other end.

        It first checks the database once, which takes at most 5 seconds. After `DatabaseUnreachableError`
        or `DatabaseNotMigratedError` it may be called again on the same entered job scheduler, so a
        host app waits for its database by calling it again after a pause. Between two calls, a stop signal is the
        host app's to handle.

        A stop lets the running job iterations finish, for at most
        `JobSchedulerSettings.worker_shutdown_timeout_seconds`. Their submitted jobs then wait for the next worker. A
        second signal changes nothing. The signal handlers from before the call are put back at its end.

        A cancellation of the task that runs this stops the worker in the same way, and `asyncio.CancelledError` is
        raised once the worker has stopped. It is the only way to stop where the event loop takes no signal handlers,
        such as outside the main thread. The signals are the host app's to handle there.

        Raises:
            SetupError: The job scheduler is not entered or was left, it runs a worker already, `bind` is a connection,
                `database_address` is missing or cannot be read, or `worker_slots` is not below the size of the
                engine's pool.
            DatabaseUnreachableError: The check could not reach the database in time, or the database refused it, such
                as for a missing right.
            DatabaseNotMigratedError: The check misses a table or a column, or another part of Procrastinate's schema.
            WorkerEndedError: The worker ended without a stop signal. The running job iterations have had the same time
                to finish as after a stop.
        """
        self._check_is_entered()
        await self._job_worker.run()

    async def submit(
        self,
        definition_class: type[JobDefinition[InputT, Any]],
        *,
        tenant: str,
        job_input: InputT,
        submitter: Submitter,
        session: AsyncSession | None = None,
        request_id: str | None = None,
    ) -> SubmitAnswer:
        """Hand work over for a tenant and answer at once.

        With `session`, the submit is part of the caller's transaction. It never commits that session.
        The caller's commit saves the submitted job together with the caller's own changes, and the
        dispatch follows that commit. A rollback of the caller drops the submitted job.

        Without `session`, the submit commits in a transaction of its own before it answers. Then:

        - The submitted job may start before the caller's data is committed, so its first job
          iteration may not find that data.
        - The submitted job stays when the caller later rolls back.
        - A caller whose submitted job needs its data submits after its own commit.
          A crash between the two then leaves the data without a submitted job.
        - A caller that needs both or neither passes its session.
        - A caller whose open transaction holds a submit on the same target would wait for itself, since the second
          submit waits until that transaction ends. Such a caller passes its session to both.

        An error of the usage guard, of the publishing hook or of a method of the job definition reaches the caller as
        it is. A transaction that the submit opened itself is then rolled back. A caller that passed its session rolls
        back itself: after an error of the publishing hook, a caller that catches it and commits keeps the
        submitted job, which the recovery task then dispatches.

        The dispatch after the commit is no part of the answer. When it fails, the error is logged. Without `session`,
        the submit waits for it. It begins no further submitted job of the tenant after 5 seconds.

        Args:
            definition_class: The class of a registered job definition.
            tenant: Whose work it is. An empty text is an ordinary value.
            job_input: The input, on the job definition's own model.
            submitter: Whether a person asks, or the host app itself.
            session: The caller's session, at the isolation level READ COMMITTED and not in autocommit mode.
            request_id: The ID of the web request that submits. It shows in `RunningJobContext`. None when no web
                request submits.

        Returns:
            `SubmitAccepted` or `SubmitDeclined`. Treat an answer that you do not know as not accepted.

        Raises:
            pydantic.ValidationError: The input is of another model than the job definition's. Or the input or the
                first state is refused by its model once it was turned into JSON and back, or has no form in JSON.
            SetupError: The job definition is not registered, the job scheduler is not entered or was left, or the
                session's engine uses another driver than Psycopg 3.
            IsolationLevelError: The session has another isolation level, or is in autocommit mode.
            CostDoesNotFitError: The usage guard says that the cost does not fit.
            SavedStateFieldError: The first state holds a field that its model does not know, as the job definition
                made it or once it was turned into JSON and back.
            TimeoutError: The publishing hook ran for longer than `JobSchedulerSettings.job_iteration_timeout_seconds`,
                or the usage guard's `estimate` for longer than `JobSchedulerSettings.usage_guard_timeout_seconds`.
            JobSchedulerError: The publishing hook ignored an error of the database or ended the transaction of its
                session. Or the hook or the usage guard waited for something that was cancelled.
        """
        self._check_is_entered()
        # Nothing reads `submitter` in this release.
        return await self._job_submitter.submit(
            definition_class, tenant=tenant, job_input=job_input, session=session, request_id=request_id
        )

    async def read(self, job_id: UUID, *, session: AsyncSession) -> SubmittedJob | None:
        """Return one submitted job.

        Args:
            job_id: The submitted job's ID.
            session: The caller's session, which is only read on.

        Returns:
            The submitted job, or None when no job record has the ID.

        Raises:
            ValueError: The job record holds a value that this release does not know, such as a status or an end cause
                that a newer release has written.
        """
        return await read_submitted_job(session, job_id)

    async def list_unfinished_watched_jobs(self, tenant: str, *, session: AsyncSession) -> Sequence[SubmittedJob]:
        """Return the tenant's watched submitted jobs that have not ended, such as for a screen that connects.

        The list holds all of them, and nothing limits their number yet.

        Args:
            tenant: The tenant that the submits named.
            session: The caller's session, which is only read on.

        Returns:
            The submitted jobs, the oldest submit first.

        Raises:
            ValueError: One of the job records holds a value that this release does not know, such as a pending reason
                that a newer release has written.
        """
        return await read_unfinished_watched_jobs(session, tenant)

    def _check_is_entered(self) -> None:
        """Raise unless the job scheduler is entered and was not left."""
        match self._phase:
            case _Phase.NOT_ENTERED:
                raise SetupError("The job scheduler is not entered yet")
            case _Phase.LEFT:
                raise SetupError("The job scheduler was left already")
            case _Phase.ENTERED:
                return
            case _:
                assert_never(self._phase)


def get_entered_parts(job_scheduler: JobScheduler) -> _JobSchedulerParts:
    """Return the parts of an entered job scheduler.

    Only the test runner of the package calls it.

    Args:
        job_scheduler: The job scheduler.

    Returns:
        The parts, with which the caller runs submitted jobs itself.

    Raises:
        SetupError: The job scheduler is not entered or was left.
    """
    job_scheduler._check_is_entered()
    return job_scheduler._parts
