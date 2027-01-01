"""Procrastinate's apps: the one that defers and finishes the package's Procrastinate jobs, and the one of a worker.

Docs: architecture/jobs/queues-and-priorities.md#queues-and-priority-values
Docs: architecture/migrations.md#the-compatibility-span
Docs: architecture/jobs/testing.md#the-test-runner
Docs: architecture/jobs/recovery.md#stalled-procrastinate-jobs
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Literal
from uuid import UUID

from procrastinate import App, JobContext, PsycopgConnector
from procrastinate.jobs import Job, Status
from procrastinate.sql import queries
from sqlalchemy.ext.asyncio import AsyncSession

from .queues import SYSTEM_QUEUE
from .storage.database import get_psycopg_connection

RECOVERY_PERIODIC_ID = "recovery"
"""The periodic ID of the recovery task, which stays the same in every release.

Procrastinate defers one tick per task name, this ID and period.
"""

SYSTEM_PRIORITY = 30
"""The `priority` of a wake-up and of the recovery task.

The Procrastinate job with the larger one runs first.
"""

# The names of the tasks stay the same in every release, since stored Procrastinate jobs hold them.
RECOVERY_TASK_NAME = "procrastinate_iteration.recover"
"""The name of the recovery task."""

RUN_SUBMITTED_JOB_TASK_NAME = "procrastinate_iteration.run_submitted_job"
"""The name of the task that runs a submitted job."""

WAKE_UP_TASK_NAME = "procrastinate_iteration.wake_up"
"""The name of the task of a wake-up."""


@dataclass(frozen=True, slots=True, kw_only=True)
class StalledJob:
    """A Procrastinate job of the package whose worker has stopped writing its heartbeat."""

    procrastinate_job_id: int
    """The ID of the Procrastinate job."""

    job_id: UUID | None
    """The ID of the submitted job that it runs, or None for a wake-up and for a tick of the recovery task."""

    @property
    def description(self) -> str:
        """What a log line calls it."""
        if self.job_id is None:
            return f"stalled Procrastinate job {self.procrastinate_job_id}"
        return f"submitted job {self.job_id} of the stalled Procrastinate job {self.procrastinate_job_id}"


def make_worker_app(
    database_address: str,
    *,
    run_submitted_job: Callable[[UUID, int], Awaitable[None]],
    run_wake_up: Callable[[str, int], Awaitable[None]],
    run_recovery: Callable[[], Awaitable[None]],
    recovery_schedule: str,
) -> App:
    """Make the app of a worker, with a body for each task of the package.

    A body ignores the arguments that it does not know, since a newer release may have deferred the job. No task has a
    retry strategy, a lock or a queueing lock.

    Args:
        database_address: The address for Procrastinate's own pool. The caller opens and closes the app.
        run_submitted_job: Gets the submitted job's ID and the ID of the Procrastinate job.
        run_wake_up: Gets the tenant and the ID of the Procrastinate job.
        run_recovery: Does the work of one tick of the recovery task.
        recovery_schedule: When Procrastinate defers a tick, as a cron expression.

    Returns:
        The app, not opened yet.
    """
    app = App(connector=PsycopgConnector(conninfo=database_address))

    @app.task(name=RUN_SUBMITTED_JOB_TASK_NAME, pass_context=True)
    async def run_submitted_job_task(context: JobContext, *, job_id: str, **unknown_arguments: object) -> None:
        await run_submitted_job(UUID(job_id), get_procrastinate_job_id(context.job))

    @app.task(name=WAKE_UP_TASK_NAME, pass_context=True)
    async def run_wake_up_task(context: JobContext, *, tenant: str, **unknown_arguments: object) -> None:
        await run_wake_up(tenant, get_procrastinate_job_id(context.job))

    # Procrastinate's annotation asks for a body whose only argument is the timestamp.
    @app.periodic(  # pyrefly: ignore[bad-argument-type]
        cron=recovery_schedule, periodic_id=RECOVERY_PERIODIC_ID
    )
    @app.task(name=RECOVERY_TASK_NAME, queue=SYSTEM_QUEUE, priority=SYSTEM_PRIORITY)
    async def run_recovery_task(timestamp: int, **unknown_arguments: object) -> None:
        await run_recovery()

    return app


async def read_stalled_jobs(app: App) -> Sequence[StalledJob]:
    """Read the Procrastinate jobs of the package whose worker was killed, by the worker's heartbeat only.

    Args:
        app: The app of a worker, opened.

    Returns:
        The stalled Procrastinate jobs, in the order in which they were deferred. Those of the host app's own tasks are
        left out.

    Raises:
        Exception: The read failed. The text of the error could show the database address.
    """
    stalled_jobs = [
        StalledJob(
            procrastinate_job_id=get_procrastinate_job_id(job),
            job_id=UUID(str(job.task_kwargs["job_id"])) if job.task_name == RUN_SUBMITTED_JOB_TASK_NAME else None,
        )
        for job in await app.job_manager.get_stalled_jobs()
        if job.task_name in (RUN_SUBMITTED_JOB_TASK_NAME, WAKE_UP_TASK_NAME, RECOVERY_TASK_NAME)
    ]
    return sorted(stalled_jobs, key=lambda stalled_job: stalled_job.procrastinate_job_id)


def get_procrastinate_job_id(job: Job) -> int:
    """Return the ID of a Procrastinate job that is stored.

    Only one that is not deferred yet has none.
    """
    if job.id is None:
        raise AssertionError("A stored Procrastinate job has an ID")
    return job.id


class ProcrastinateJobWriter:
    """The writer of the package's Procrastinate jobs, in the transaction of a session.

    A task is deferred by its name, so a process that only submits needs no body of a task. Such a process
    never opens Procrastinate's own pool either.

    Procrastinate prints the arguments of a job into its log lines, so they hold IDs only.
    """

    LATENCY_SENSITIVE_PRIORITY: ClassVar[int] = 20
    """The `priority` of a job that runs a submitted job.

    The Procrastinate job with the larger one runs first.
    """

    def __init__(self) -> None:
        """Make Procrastinate's app, without a connection to the database."""
        self.app = App(connector=PsycopgConnector())

    async def defer_submitted_job(self, session: AsyncSession, *, job_id: UUID, queue: str) -> int:
        """Defer the Procrastinate job that runs a submitted job.

        Args:
            session: The session of the transaction that gives the submitted job its permit.
            job_id: The submitted job's ID.
            queue: The submitted job's queue.

        Returns:
            The ID of the Procrastinate job.

        Raises:
            SetupError: The session's engine uses another driver than Psycopg 3.
        """
        return await self.app.configure_task(
            RUN_SUBMITTED_JOB_TASK_NAME,
            queue=queue,
            priority=self.LATENCY_SENSITIVE_PRIORITY,
            connection=await get_psycopg_connection(session),
        ).defer_async(job_id=str(job_id))

    async def defer_wake_up(self, session: AsyncSession, *, tenant: str, due_at: datetime) -> int:
        """Defer the Procrastinate job that wakes a tenant's waiting list up.

        Args:
            session: The session of the transaction that writes the wake-up.
            tenant: The tenant.
            due_at: The time before which it does not run.

        Returns:
            The ID of the Procrastinate job.

        Raises:
            SetupError: The session's engine uses another driver than Psycopg 3.
        """
        return await self.app.configure_task(
            WAKE_UP_TASK_NAME,
            queue=SYSTEM_QUEUE,
            priority=SYSTEM_PRIORITY,
            schedule_at=due_at,
            connection=await get_psycopg_connection(session),
        ).defer_async(tenant=tenant)

    async def finish_job_as_succeeded(self, session: AsyncSession, procrastinate_job_id: int) -> None:
        """Mark a Procrastinate job as succeeded, for the test runner, which runs submitted jobs without a worker.

        Args:
            session: The session of the transaction to write in.
            procrastinate_job_id: The ID of the Procrastinate job.

        Raises:
            Exception: As from `finish_job`.
        """
        await self.finish_job(session, procrastinate_job_id, status=Status.SUCCEEDED)

    async def finish_job(
        self, session: AsyncSession, procrastinate_job_id: int, *, status: Literal[Status.SUCCEEDED, Status.FAILED]
    ) -> None:
        """Mark a Procrastinate job as finished, for one that no worker of Procrastinate finishes.

        Args:
            session: The session of the transaction to write in.
            procrastinate_job_id: The ID of the Procrastinate job. A worker may not have fetched it yet.
            status: The status that it gets.

        Raises:
            SetupError: The session's engine uses another driver than Psycopg 3.
            procrastinate.exceptions.ConnectorException: The Procrastinate job does not exist or has ended already.
        """
        # Procrastinate's own method for it takes no connection, so this is its query on the session's.
        await self.app.connector.execute_query_one_async_with_connection(
            await get_psycopg_connection(session),
            query=queries["finish_job"],
            job_id=procrastinate_job_id,
            status=status.value,
            delete_job=False,
        )
