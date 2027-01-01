"""The recovery task and its repair tick.

Docs: architecture/jobs/recovery.md#the-recovery-task
Docs: architecture/jobs/recovery.md#stalled-procrastinate-jobs
Docs: architecture/jobs/periodic-tasks.md#a-tick
Docs: architecture/jobs/observability.md#logs
"""

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Protocol, TypeVar

from sqlalchemy import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession

from procrastinate_iteration._internal.address_errors import describe_address_error
from procrastinate_iteration._internal.dispatch.dispatcher import Dispatcher
from procrastinate_iteration._internal.ending_log import EndingLogLine
from procrastinate_iteration._internal.host_app_calls.change_publisher import ChangePublisher
from procrastinate_iteration._internal.logger_name import LOGGER_NAME
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter, StalledJob
from procrastinate_iteration._internal.storage.database import JobDatabase
from procrastinate_iteration._internal.storage.job_records import JobRecordInUseError
from procrastinate_iteration.settings import JobSchedulerSettings

from .recovery_queries import (
    JobCandidate,
    UnusedPermit,
    make_limit_condition,
    make_lost_condition,
    read_job_candidates,
    read_lost_wake_ups,
    read_unused_permits,
)
from .recovery_writes import RecoveryWriter, RepairedJob

logger = logging.getLogger(LOGGER_NAME)


class RepairCandidate(Protocol):
    """A row that a repair may concern."""

    @property
    def description(self) -> str:
        """What a log line calls it."""
        ...


CandidateT = TypeVar("CandidateT", bound=RepairCandidate)


class RecoveryTask:
    """The body of the recovery task.

    Several ticks may work at the same time.
    """

    def __init__(
        self,
        *,
        job_database: JobDatabase,
        dispatcher: Dispatcher,
        job_writer: ProcrastinateJobWriter,
        change_publisher: ChangePublisher,
        settings: JobSchedulerSettings,
    ) -> None:
        """Take what the repairs need of the job scheduler.

        Args:
            job_database: Opens the transactions of the repairs.
            dispatcher: Makes up for the missed dispatches.
            job_writer: Defers and finishes the Procrastinate jobs.
            change_publisher: Tells the host app of the writes of a watched submitted job.
            settings: The settings, for the times, the limits and the amount of work.
        """
        self.job_database = job_database
        self.dispatcher = dispatcher
        self.recovery_writer = RecoveryWriter(
            job_database=job_database, job_writer=job_writer, change_publisher=change_publisher, settings=settings
        )
        self.settings = settings

    async def run(
        self, *, read_stalled_jobs: Callable[[], Awaitable[Sequence[StalledJob]]], stop_flag: asyncio.Event
    ) -> None:
        """Wait a random time, then make every repair once.

        An error in a repair is logged, and holds up neither the next row nor the next repair.

        Args:
            read_stalled_jobs: Reads the package's stalled Procrastinate jobs.
            stop_flag: Says that the worker is told to stop. The tick then ends before its next row.

        Raises:
            TimeoutError: The repairs took longer than the longest time of a run without job iterations. Procrastinate
                logs it as the error of the tick, and the next tick goes on.
        """
        # A random delay, so that the repairs do not line up with other timed work. Waiting for the stop flag instead of
        # sleeping lets a stop end it early. The timeout is the normal end.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(random.uniform(0, self.settings.recovery_max_delay_seconds)):
                await stop_flag.wait()
        async with asyncio.timeout(self.settings.job_single_run_timeout_seconds):
            await RecoveryTick(
                job_database=self.job_database,
                dispatcher=self.dispatcher,
                recovery_writer=self.recovery_writer,
                settings=self.settings,
                read_stalled_jobs=read_stalled_jobs,
                should_stop=stop_flag.is_set,
            ).run()


class RecoveryTick:
    """The repairs of one tick."""

    def __init__(
        self,
        *,
        job_database: JobDatabase,
        dispatcher: Dispatcher,
        recovery_writer: RecoveryWriter,
        settings: JobSchedulerSettings,
        read_stalled_jobs: Callable[[], Awaitable[Sequence[StalledJob]]],
        should_stop: Callable[[], bool],
    ) -> None:
        self.job_database = job_database
        self.dispatcher = dispatcher
        self.recovery_writer = recovery_writer
        self.settings = settings
        self.read_stalled_jobs = read_stalled_jobs
        self.should_stop = should_stop
        # Replaced at the start of each part
        self.part_timeout = asyncio.timeout(None)
        self.tenants_to_dispatch: set[str] = set()

    async def run(self) -> None:
        """Make the repairs in four parts, those first whose delay would hold up submitted jobs.

        Each part has a quarter of the time, so one that takes too long, such as with a usage guard that hangs, does not
        keep the next ones from their work.
        """
        # Each part: its repairs, each with its name for the log
        tick_parts = (
            (("the stalled Procrastinate jobs", self.rescue_stalled_jobs),),
            (
                ("the lost wake-ups", self.replace_lost_wake_ups),
                ("the missed dispatches", self.make_missed_dispatches),
            ),
            (
                ("the submitted jobs without a Procrastinate job", self.put_back_lost_jobs),
                ("the permits without a run", self.release_unused_permits),
                ("the limits", self.apply_limits),
            ),
            # After the limits, so that no submitted job is dispatched that waits for too long already
            (("the dispatches of what was put back", self.dispatch_put_back_jobs),),
        )
        for repairs in tick_parts:
            if self.should_stop():
                return
            await self.run_part(repairs, timeout_seconds=self.settings.job_single_run_timeout_seconds / len(tick_parts))

    async def run_part(
        self, repairs: Sequence[tuple[str, Callable[[], Awaitable[None]]]], *, timeout_seconds: float
    ) -> None:
        """Make some repairs within a time limit, and log the error of each that fails."""
        self.part_timeout = asyncio.timeout(timeout_seconds)
        with contextlib.suppress(TimeoutError):
            async with self.part_timeout:
                for repair_name, repair in repairs:
                    if self.should_end_part():
                        break
                    try:
                        await repair()
                    except Exception:
                        logger.exception("The recovery task could not go on with %s", repair_name)
        # Asked for itself, since the host app's code may have ignored the cut
        if self.part_timeout.expired():
            logger.warning(
                "The recovery task ran out of time, %s seconds, during this part of its work: %s. Its next run goes on"
                " with it",
                timeout_seconds,
                ", ".join(repair_name for repair_name, _ in repairs),
            )

    def should_end_part(self) -> bool:
        """Return whether the worker is told to stop, or the time of the current part is over."""
        return self.should_stop() or self.part_timeout.expired()

    async def rescue_stalled_jobs(self) -> None:
        """Rescue the submitted jobs of killed workers, and mark every stalled Procrastinate job as finished."""
        try:
            stalled_jobs = await self.read_stalled_jobs()
        except Exception as error:
            error_class_names = describe_address_error(error)
            if error_class_names is None:
                raise
            logger.error(
                "The recovery task could not read the stalled Procrastinate jobs. The classes of the error: %s",
                error_class_names,
            )
            return
        await self.repair_each(stalled_jobs, self.rescue_stalled_job, max_count=self.settings.recovery_max_rows_per_run)

    async def rescue_stalled_job(self, stalled_job: StalledJob) -> None:
        """Rescue the submitted job of a stalled Procrastinate job, if it has one, then finish the latter.

        A crash in between leaves a stalled Procrastinate job that no permit names, which the next tick only finishes.
        """
        if stalled_job.job_id is not None:
            rescued_job = await self.recovery_writer.rescue(
                stalled_job.job_id, procrastinate_job_id=stalled_job.procrastinate_job_id
            )
            if rescued_job is not None:
                self.log_rescue(rescued_job)
        await self.recovery_writer.finish_stalled_procrastinate_job(stalled_job.procrastinate_job_id)

    async def replace_lost_wake_ups(self) -> None:
        """Replace the wake-ups that will not run, which would block every later one of their tenants."""
        await self.repair_in_batches(read_lost_wake_ups, self.recovery_writer.replace_lost_wake_up)

    async def make_missed_dispatches(self) -> None:
        """Dispatch or postpone the due entries of all tenants."""
        await self.run_dispatcher(None)

    async def put_back_lost_jobs(self) -> None:
        """Put the submitted jobs that nothing will run back on their waiting lists, or end them at a limit."""

        async def put_back(candidate: JobCandidate) -> None:
            repaired_job = await self.recovery_writer.put_back(candidate.job_id)
            if repaired_job is None:
                return
            if repaired_job.ending is not None:
                self.log_ending_of(repaired_job)
                return
            self.tenants_to_dispatch.add(repaired_job.changed_job.tenant)
            logger.info(
                "The submitted job %s of `%s` for the tenant %s had no Procrastinate job, and is back on the waiting"
                " list",
                *repaired_job.changed_job.log_arguments,
            )

        await self.repair_jobs(make_lost_condition(), put_back)

    async def release_unused_permits(self) -> None:
        """Delete the permits that no run uses, of submitted jobs that have ended or wait for a dispatch."""

        async def release(unused_permit: UnusedPermit) -> None:
            if await self.recovery_writer.release_unused_permit(unused_permit.job_id):
                logger.info("The permit of the submitted job %s, which no run used, is released", unused_permit.job_id)

        await self.repair_in_batches(read_unused_permits, release)

    async def apply_limits(self) -> None:
        """End the pending submitted jobs that have reached a limit."""

        async def end_at_limit(candidate: JobCandidate) -> None:
            ended_job = await self.recovery_writer.end_at_limit(candidate.job_id)
            if ended_job is not None:
                self.log_ending_of(ended_job)

        await self.repair_jobs(make_limit_condition(self.settings), end_at_limit)

    async def dispatch_put_back_jobs(self) -> None:
        """Run the dispatcher for each tenant with a submitted job that this tick has put back."""
        for tenant in sorted(self.tenants_to_dispatch):
            await self.run_dispatcher(tenant)

    async def run_dispatcher(self, tenant: str | None) -> None:
        """Run the dispatcher for a tenant, or for all of them, with the amount of work of one repair."""
        await self.dispatcher.run(
            tenant, max_entries_count=self.settings.recovery_max_rows_per_run, should_stop=self.should_end_part
        )

    async def repair_jobs(
        self, condition: ColumnElement[bool], repair: Callable[[JobCandidate], Awaitable[None]]
    ) -> None:
        """Repair the submitted jobs whose job record meets a condition."""
        await self.repair_in_batches(
            lambda session, last_candidate, max_count: read_job_candidates(
                session, condition, last_candidate=last_candidate, max_count=max_count
            ),
            repair,
        )

    async def repair_in_batches(
        self,
        read_batch: Callable[[AsyncSession, CandidateT | None, int], Awaitable[Sequence[CandidateT]]],
        repair: Callable[[CandidateT], Awaitable[None]],
    ) -> None:
        """Read the rows in batches and repair them, up to the limit of one run."""
        last_candidate: CandidateT | None = None
        remaining_count = self.settings.recovery_max_rows_per_run
        while remaining_count > 0 and not self.should_end_part():
            max_count = min(self.settings.recovery_batch_size, remaining_count)
            async with self.job_database.begin_transaction(should_limit_lock_waits=True) as session:
                candidates = await read_batch(session, last_candidate, max_count)
            if not candidates:
                return
            remaining_count -= await self.repair_each(candidates, repair, max_count=remaining_count)
            last_candidate = candidates[-1]

    async def repair_each(
        self, candidates: Iterable[CandidateT], repair: Callable[[CandidateT], Awaitable[None]], *, max_count: int
    ) -> int:
        """Repair rows until the part has to end, and log the error of each that fails.

        Return the number of the repaired rows, which ends the work at `max_count`. One that failed or was left out does
        not count, since such rows would otherwise keep the rest from their turn.
        """
        repaired_count = 0
        for candidate in candidates:
            if repaired_count == max_count or self.should_end_part():
                break
            try:
                await repair(candidate)
            except JobRecordInUseError:
                logger.debug(
                    "The recovery task leaves out the %s, since another transaction has locked its job record",
                    candidate.description,
                )
            except Exception:
                logger.exception("The recovery task could not repair the %s", candidate.description)
            else:
                repaired_count += 1
        return repaired_count

    def log_rescue(self, rescued_job: RepairedJob) -> None:
        """Log a rescue, as a warning since a worker died, or the ending that took its place."""
        if rescued_job.ending is not None:
            self.log_ending_of(rescued_job)
            return
        logger.warning(
            "The submitted job %s of `%s` for the tenant %s goes on in a new Procrastinate job, since its worker was"
            " killed. Its rescues so far: %s",
            *rescued_job.changed_job.log_arguments,
            rescued_job.rescues_count,
        )

    @staticmethod
    def log_ending_of(ended_job: RepairedJob) -> None:
        """Log the ending of a submitted job, if the repair has ended it.

        The line carries no exception, since this process caught none for it.
        """
        if ended_job.ending is not None:
            EndingLogLine(
                changed_job=ended_job.changed_job,
                ending=ended_job.ending,
                last_error=ended_job.last_error,
                external_calls_count=ended_job.external_calls_count,
                unexpected_error=None,
            ).write()
