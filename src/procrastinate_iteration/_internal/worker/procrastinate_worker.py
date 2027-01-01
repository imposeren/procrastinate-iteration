"""Procrastinate's worker, run with the settings of the job scheduler, and telling the loops when it ends by itself.

Docs: architecture/setup.md#a-worker
Docs: architecture/jobs/stopping-and-cancellation.md#a-worker-that-is-told-to-stop
"""

import asyncio
import logging
from collections.abc import Callable, Iterable
from typing import Any

from procrastinate import App
from procrastinate.jobs import Job, Status
from procrastinate.manager import JobManager
from procrastinate.worker import Worker
from psycopg.errors import RaiseException
from typing_extensions import override

from procrastinate_iteration._internal.address_errors import describe_address_error
from procrastinate_iteration._internal.logger_name import LOGGER_NAME
from procrastinate_iteration.settings import JobSchedulerSettings

logger = logging.getLogger(LOGGER_NAME)

FINISH_RETRY_DELAYS_S = (0.5, 1, 2)
"""The waits before the next tries to write the end of a Procrastinate job.

When the try after the last wait fails too, the error is raised.
"""


class StopReportingWorker(Worker):
    """A Procrastinate worker that reports its stop, also when Procrastinate stops it after an error of a side task."""

    def __init__(self, app: App, *, report_stop: Callable[[], None], **options: Any) -> None:
        super().__init__(app, **options)
        self.report_stop = report_stop

    @override
    def stop(self) -> None:
        """Report the stop, then stop."""
        self.report_stop()
        super().stop()


class WorkerJobManager(JobManager):
    """A job manager that reports the stop after a failed fetch, and tries the write of a job's end again.

    A failed fetch ends Procrastinate's worker without a call of its `stop`. A failed write of an end would leave the
    Procrastinate job `doing` under a worker that is alive, where the recovery task does not look for it.
    """

    def __init__(self, app: App, *, report_stop: Callable[[], None]) -> None:
        super().__init__(app.connector)
        self.report_stop = report_stop

    @override
    async def fetch_job(self, queues: Iterable[str] | None, worker_id: int) -> Job | None:
        """Fetch a job, and tell of the stop when that fails."""
        try:
            return await super().fetch_job(queues=queues, worker_id=worker_id)
        except Exception:
            self.report_stop()
            raise

    @override
    async def finish_job(self, job: Job, status: Status, delete_job: bool) -> None:
        """Write the end of a job, with a few more tries after an error.

        A try whose connection broke may have been committed all the same. Procrastinate's statement changes only a job
        that has not ended, and refuses any other, so a later try cannot finish the job twice.
        """
        finish_error: Exception | None = None
        for delay_s in (0, *FINISH_RETRY_DELAYS_S):
            await asyncio.sleep(delay_s)
            try:
                await super().finish_job(job=job, status=status, delete_job=delete_job)
                return
            except Exception as error:
                if isinstance(error.__cause__, RaiseException):
                    if finish_error is None:
                        raise
                    # The job has ended, by an earlier try.
                    return
                finish_error = error
        if finish_error is not None:
            logger.error(
                "The end of the Procrastinate job %s could not be written. The classes of the error: %s",
                job.id,
                describe_address_error(finish_error) or type(finish_error).__name__,
            )
            raise finish_error


async def run_procrastinate_worker(
    app: App, *, settings: JobSchedulerSettings, report_stop: Callable[[], None]
) -> None:
    """Run Procrastinate's worker until it is cancelled or ends by itself.

    Running jobs get the graceful timeout.

    Args:
        app: The app of the worker, opened.
        settings: The settings, for the queues, the worker slots and the times.
        report_stop: Called when the worker begins to stop, for whatever reason, and before it waits for running jobs.
            It may be called more than once.

    Raises:
        Exception: An error of the worker. After an error of one of its side tasks it returns instead.
        asyncio.CancelledError: The current task was cancelled. The worker has stopped by then.
    """
    app.job_manager = WorkerJobManager(app, report_stop=report_stop)
    await StopReportingWorker(
        app,
        report_stop=report_stop,
        # A list, since Psycopg would send a tuple as a row and not as an array.
        queues=list(settings.served_queues),
        concurrency=settings.worker_slots,
        fetch_job_polling_interval=settings.worker_poll_interval_seconds,
        shutdown_graceful_timeout=settings.worker_shutdown_timeout_seconds,
        install_signal_handlers=False,
    ).run()
