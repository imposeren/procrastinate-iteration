"""The worker run: Procrastinate's worker from the check of the database to a stop.

Docs: architecture/setup.md#a-worker
Docs: architecture/setup.md#a-database-that-cannot-be-used
Docs: architecture/setup.md#database-connections
Docs: architecture/setup.md#allowed-values
Docs: architecture/jobs/stopping-and-cancellation.md#a-worker-that-is-told-to-stop
Docs: architecture/jobs/queues-and-priorities.md#workers-and-queues
Docs: architecture/jobs/releases.md#a-retired-or-renamed-job-definition
"""

import asyncio
import logging
from collections.abc import Mapping
from typing import ClassVar
from uuid import UUID

import psycopg
from procrastinate import App
from psycopg.conninfo import conninfo_to_dict

from procrastinate_iteration._internal.address_errors import describe_address_error
from procrastinate_iteration._internal.dispatch.dispatcher import Dispatcher
from procrastinate_iteration._internal.job_definitions.registry import JobDefinitionRegistry
from procrastinate_iteration._internal.logger_name import LOGGER_NAME
from procrastinate_iteration._internal.loop.loop import JobRunner
from procrastinate_iteration._internal.procrastinate_app import make_worker_app, read_stalled_jobs
from procrastinate_iteration._internal.recovery.recovery import RecoveryTask
from procrastinate_iteration._internal.storage.database import JobDatabase
from procrastinate_iteration.errors import SetupError, WorkerEndedError
from procrastinate_iteration.settings import JobSchedulerSettings

from .database_check import DatabaseCheck
from .procrastinate_worker import run_procrastinate_worker
from .stop_signals import StopSignalHandlers

logger = logging.getLogger(LOGGER_NAME)


class JobWorker:
    """The worker of a job scheduler, which makes one run at a time."""

    SIGNAL_DELIVERY_PASSES: ClassVar[int] = 2
    """The event loop takes a signal in one pass and calls its handler in the next one."""

    def __init__(
        self,
        *,
        database_address: str | None,
        registry: JobDefinitionRegistry,
        job_database: JobDatabase,
        dispatcher: Dispatcher,
        job_runner: JobRunner,
        recovery_task: RecoveryTask,
        settings: JobSchedulerSettings,
    ) -> None:
        """Take what the worker needs of the job scheduler.

        Args:
            database_address: The address for Procrastinate's own connections, as the host app passed it in.
            registry: The registered job definitions.
            job_database: Opens the package's own transactions.
            dispatcher: Does the work of the wake-ups.
            job_runner: Runs the Procrastinate jobs of the submitted jobs.
            recovery_task: Does the work of the recovery task's ticks.
            settings: The settings, for the queues, the worker slots and the times.
        """
        self.database_address = database_address
        self.registry = registry
        self.job_database = job_database
        self.dispatcher = dispatcher
        self.job_runner = job_runner
        self.recovery_task = recovery_task
        self.settings = settings
        self.is_running = False

    async def run(self) -> None:
        """Run the worker until a stop signal or a cancellation, both of which let the running job iterations finish.

        Raises:
            SetupError: The worker runs already, or what the host app passed in does not fit a worker.
            DatabaseUnreachableError: The check could not reach the database in time, or the database refused it.
            DatabaseNotMigratedError: The check misses something in the database.
            WorkerEndedError: The worker ended without being told to stop.
            asyncio.CancelledError: The current task was cancelled. The worker has stopped by then.
        """
        if self.is_running:
            raise SetupError("The job scheduler runs a worker already")
        database_address = self.check_setup_and_get_address()
        self.is_running = True
        try:
            await self.run_until_stop(database_address)
        finally:
            self.is_running = False

    def check_setup_and_get_address(self) -> str:
        """Return the database address.

        Raise when the worker cannot run with what the host app passed in.
        """
        if self.job_database.is_on_test_connection:
            raise SetupError("A worker needs a job scheduler that is built on an engine, and not on a connection")
        if self.database_address is None:
            raise SetupError("A worker needs the `database_address` of the job scheduler")
        if not self.is_readable_address(self.database_address):
            raise SetupError(
                "The `database_address` cannot be read. It has to be a `libpq` URI or connection string, such as"
                " `postgresql://user@host/database`"
            )
        pool_size = self.job_database.pool_size
        if pool_size is not None and self.settings.worker_slots >= pool_size:
            raise SetupError(
                "`worker_slots` has to be below the size of the engine's pool",
                details=f"{self.settings.worker_slots} worker slots, a pool of {pool_size}",
            )
        return self.database_address

    async def run_until_stop(self, database_address: str) -> None:
        """Run the worker until it ends by itself or was told to stop by a signal or a cancellation, and has stopped.

        Raise what ended the worker without a stop, or `CancelledError` after a cancellation.
        """
        # Says that a stop was asked for. The stop flag of the loops is also set when the worker ends by itself.
        stop_requested_flag = asyncio.Event()
        stop_flag = asyncio.Event()
        serving_task = asyncio.create_task(self.serve(database_address, stop_flag=stop_flag))

        # The first stop signal or cancellation becomes one cancellation of the task. That ends the check of the
        # database at once. Procrastinate's worker answers it by waiting for its running jobs, and a second one would
        # abort them. So whatever comes after the first one changes nothing.
        def request_stop() -> None:
            if not stop_requested_flag.is_set():
                stop_requested_flag.set()
                stop_flag.set()
                serving_task.cancel()

        is_cancelled = False
        has_ended = False
        with StopSignalHandlers(asyncio.get_running_loop()).handle(request_stop):
            while not has_ended:
                try:
                    await self.wait_for_end(serving_task)
                    has_ended = True
                except asyncio.CancelledError:
                    is_cancelled = True
                    request_stop()
        if not stop_requested_flag.is_set():
            serving_task.result()
            return
        error = None if serving_task.cancelled() else serving_task.exception()
        if isinstance(error, WorkerEndedError):
            # The end was asked for. Only what went wrong in it matters, and one without a cause is logged already.
            error = error.__cause__
        if error is not None:
            logger.error("An error came up while the worker was stopping", exc_info=error)
        if is_cancelled:
            raise asyncio.CancelledError

    async def serve(self, database_address: str, *, stop_flag: asyncio.Event) -> None:
        """Check the database, then run Procrastinate's worker.

        It ends only with an exception.
        """
        self.log_unknown_definitions(
            await DatabaseCheck(database_address, self.job_database).check_and_count_unfinished_jobs()
        )
        await self.run_procrastinate_worker(database_address, stop_flag=stop_flag)

    def log_unknown_definitions(self, unfinished_jobs_counts: Mapping[str, int]) -> None:
        """Log each job definition that this process does not know although submitted jobs still need it."""
        for name, jobs_count in unfinished_jobs_counts.items():
            if self.registry.find_by_name(name) is None:
                logger.error(
                    "This process does not know the job definition `%s`, whose submitted jobs have not all ended (%s"
                    " left)",
                    name,
                    jobs_count,
                )

    async def run_procrastinate_worker(self, database_address: str, *, stop_flag: asyncio.Event) -> None:
        """Run Procrastinate's worker on a pool of its own, and raise when it ends by itself."""

        async def run_submitted_job(job_id: UUID, procrastinate_job_id: int) -> None:
            await self.job_runner.run(job_id, procrastinate_job_id=procrastinate_job_id, should_stop=stop_flag.is_set)

        async def run_recovery() -> None:
            await self.recovery_task.run(read_stalled_jobs=lambda: read_stalled_jobs(app), stop_flag=stop_flag)

        app = make_worker_app(
            database_address,
            run_submitted_job=run_submitted_job,
            run_wake_up=self.run_wake_up,
            run_recovery=run_recovery,
            recovery_schedule=self.settings.recovery_schedule,
        )
        worker_error: Exception | None = None
        try:
            try:
                await app.open_async()
                await run_procrastinate_worker(app, settings=self.settings, report_stop=stop_flag.set)
            finally:
                await self.close_app(app)
        except Exception as error:  # noqa: BLE001 - every end without a stop is a failure of the worker
            worker_error = error
        ended_error = WorkerEndedError("The worker ended without a stop signal")
        # Out here, the error has not even a hidden context with the address.
        if worker_error is None:
            raise ended_error
        error_class_names = describe_address_error(worker_error)
        if error_class_names is not None:
            # The raised error tells the caller already, who decides how bad the end is.
            logger.warning(
                "The worker ended with an error whose text could show the database address. Its classes: %s",
                error_class_names,
            )
            raise ended_error
        raise ended_error from worker_error

    async def run_wake_up(self, tenant: str, procrastinate_job_id: int) -> None:
        """Do the work of a wake-up within the longest time of a run without job iterations."""
        async with asyncio.timeout(self.settings.job_single_run_timeout_seconds):
            await self.dispatcher.run_wake_up(tenant, procrastinate_job_id=procrastinate_job_id)

    async def wait_for_end(self, serving_task: asyncio.Task[None]) -> None:
        """Return once the task has ended and a stop signal that had arrived by then has reached its handler."""
        await asyncio.wait([serving_task])
        for _ in range(self.SIGNAL_DELIVERY_PASSES):
            await asyncio.sleep(0)

    @staticmethod
    def is_readable_address(database_address: str) -> bool:
        """Return whether Psycopg can read an address.

        Psycopg's error would show the address, so it goes no further.
        """
        try:
            conninfo_to_dict(database_address)
        except (psycopg.Error, ValueError):
            return False
        return True

    @staticmethod
    async def close_app(app: App) -> None:
        """Close Procrastinate's pool to the end, also when a stop comes meanwhile."""
        closing_task = asyncio.create_task(app.close_async())
        try:
            await asyncio.shield(closing_task)
        except asyncio.CancelledError:
            await closing_task
            raise
