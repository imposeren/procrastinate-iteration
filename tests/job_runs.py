"""Submits and runs of the job definitions in `crm_jobs`, and ticks of the recovery task."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from procrastinate import App, PsycopgConnector
from sqlalchemy import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from crm_jobs import ImportContacts, ImportInput
from database_rows import insert_dispatched_job, read_rows_of
from procrastinate_iteration._internal.dispatch.dispatcher import Dispatcher
from procrastinate_iteration._internal.host_app_calls.change_publisher import ChangePublisher
from procrastinate_iteration._internal.job_definitions.registry import JobDefinitionRegistry
from procrastinate_iteration._internal.loop.loop import JobRunner
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter, StalledJob, read_stalled_jobs
from procrastinate_iteration._internal.recovery.recovery import RecoveryTask
from procrastinate_iteration._internal.storage.database import JobDatabase
from procrastinate_iteration._internal.storage.tables import job_records, waiting_entries
from procrastinate_iteration.definitions import JobDefinition
from procrastinate_iteration.publishing import PublishingHook
from procrastinate_iteration.scheduler import JobScheduler
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.submitted_jobs import SubmitAnswer, Submitter
from procrastinate_iteration.testing import AlwaysGoUsageGuard, SettingsForTests
from procrastinate_iteration.usage_guard import UsageGuard

JOBS_COUNT_AFTER_FIRST_RUN = 1
"""A value for `procrastinate_jobs_count` that makes the next run the second one, which logs no start."""

QUIET_RECOVERY_SCHEDULE = "0 0 29 2 *"
"""A schedule by which a worker defers no tick of the recovery task during a test.

A worker that starts also defers the last tick of the ten minutes before, so an ordinary schedule gives one at once.
"""

RUN_ONCE_PROCRASTINATE_JOB_ID = 7
"""The ID of the Procrastinate job that `run_once` runs the submitted job in."""

# Settings of the loop's tests: the common ones, then those that change one value of them
RETRY_SETTINGS = JobSchedulerSettings(
    job_retry_first_delay_seconds=100,
    job_retry_delay_growth=2,
    job_retry_max_delay_seconds=1000,
    job_retry_max_jitter_seconds=0,
    job_checkpoint_seconds=3600,
)
"""Delays that do not pass during a test, and a checkpoint after ten job iterations."""

EACH_TIME_CHECKPOINT_SETTINGS = RETRY_SETTINGS.model_copy(update={"job_checkpoint_iterations": 1})
"""`RETRY_SETTINGS` with a checkpoint after each job iteration."""

ONE_SECOND_TIMEOUT_SETTINGS = RETRY_SETTINGS.model_copy(update={"job_iteration_timeout_seconds": 1})
"""`RETRY_SETTINGS` with the smallest time limit of a job iteration that the settings allow."""

# The settings refuse a time below one second, and `model_copy` does not check it.
SHORT_USAGE_GUARD_TIME_SETTINGS = RETRY_SETTINGS.model_copy(update={"usage_guard_timeout_seconds": 0.1})
"""`RETRY_SETTINGS` with a time limit of a call of the usage guard that a test can wait for."""


@dataclass(frozen=True)
class ImportRun:
    """What `run_once` leaves in the database."""

    job_id: UUID
    """The ID of the submitted job."""

    record: RowMapping
    """Its job record."""

    entries: Sequence[RowMapping]
    """The waiting list, which has no entry after an ending."""


def should_stop_by_default() -> bool:
    return False


def make_registry(
    settings: JobSchedulerSettings, definitions: Iterable[JobDefinition[Any, Any]]
) -> JobDefinitionRegistry:
    registry = JobDefinitionRegistry(settings)
    for definition in definitions:
        registry.register(definition)
    return registry


def make_dispatcher_with_registry(
    bind: AsyncEngine | AsyncConnection,
    registry: JobDefinitionRegistry,
    *,
    settings: JobSchedulerSettings,
    usage_guard: UsageGuard[Any],
) -> Dispatcher:
    return Dispatcher(
        registry=registry,
        job_database=JobDatabase(bind, lock_wait_timeout_seconds=settings.lock_wait_timeout_seconds),
        usage_guard=usage_guard,
        settings=settings,
        job_writer=ProcrastinateJobWriter(),
    )


def make_job_runner(
    bind: AsyncEngine | AsyncConnection,
    *definitions: JobDefinition[Any, Any],
    settings: JobSchedulerSettings | None = None,
    dispatcher: Dispatcher | None = None,
    usage_guard: UsageGuard[Any] | None = None,
    publishing_hook: PublishingHook | None = None,
) -> JobRunner:
    """Make the loop with the job definitions, and with a real dispatcher when the test gives none."""
    if settings is None:
        settings = JobSchedulerSettings()
    if usage_guard is None:
        usage_guard = AlwaysGoUsageGuard()
    registry = make_registry(settings, definitions)
    if dispatcher is None:
        dispatcher = make_dispatcher_with_registry(bind, registry, settings=settings, usage_guard=usage_guard)
    return JobRunner(
        registry=registry,
        job_database=JobDatabase(bind, lock_wait_timeout_seconds=settings.lock_wait_timeout_seconds),
        dispatcher=dispatcher,
        usage_guard=usage_guard,
        settings=settings,
        job_writer=ProcrastinateJobWriter(),
        change_publisher=ChangePublisher(publishing_hook, timeout_seconds=settings.job_iteration_timeout_seconds),
    )


def make_job_scheduler(
    bind: AsyncEngine | AsyncConnection,
    *definitions: JobDefinition[Any, Any],
    usage_guard: UsageGuard[Any] | None = None,
    settings: JobSchedulerSettings | None = None,
    database_address: str | None = None,
    publishing_hook: PublishingHook | None = None,
) -> JobScheduler:
    """Make a job scheduler with the job definitions, not entered yet."""
    job_scheduler = JobScheduler(
        bind,
        usage_guard=AlwaysGoUsageGuard() if usage_guard is None else usage_guard,
        settings=SettingsForTests(recovery_schedule=QUIET_RECOVERY_SCHEDULE) if settings is None else settings,
        database_address=database_address,
        publishing_hook=publishing_hook,
    )
    for definition in definitions:
        job_scheduler.register(definition)
    return job_scheduler


async def submit_import(
    job_scheduler: JobScheduler,
    *,
    definition_class: type[JobDefinition[Any, Any]] = ImportContacts,
    tenant: str = "acme",
    job_input: Any = None,
    session: AsyncSession | None = None,
    request_id: str | None = None,
) -> SubmitAnswer:
    """Submit an import for a person, by default of the job definition without a cost check."""
    return await job_scheduler.submit(
        definition_class,
        tenant=tenant,
        job_input=ImportInput() if job_input is None else job_input,
        submitter=Submitter.PERSON,
        session=session,
        request_id=request_id,
    )


async def run_once(
    engine: AsyncEngine,
    definition: JobDefinition[Any, Any],
    *,
    settings: JobSchedulerSettings = RETRY_SETTINGS,
    usage_guard: UsageGuard[Any] | None = None,
    publishing_hook: PublishingHook | None = None,
    should_stop: Callable[[], bool] = should_stop_by_default,
    tenant: str = "acme",
    **changed_values: object,
) -> ImportRun:
    """Run an import with a permit once.

    `changed_values` are values for columns of the job record, in place of the default ones.
    """
    job_id = await insert_dispatched_job(
        engine,
        procrastinate_job_id=RUN_ONCE_PROCRASTINATE_JOB_ID,
        job_definition_name=definition.name,
        tenant=tenant,
        **changed_values,
    )
    await make_job_runner(
        engine, definition, settings=settings, usage_guard=usage_guard, publishing_hook=publishing_hook
    ).run(job_id, procrastinate_job_id=RUN_ONCE_PROCRASTINATE_JOB_ID, should_stop=should_stop)
    [record] = await read_rows_of(engine, job_records)
    return ImportRun(job_id=job_id, record=record, entries=await read_rows_of(engine, waiting_entries))


async def run_recovery(
    engine: AsyncEngine,
    *definitions: JobDefinition[Any, Any],
    settings: JobSchedulerSettings | None = None,
    usage_guard: UsageGuard[Any] | None = None,
    publishing_hook: PublishingHook | None = None,
    stop_flag: asyncio.Event | None = None,
    after_read: Callable[[], Awaitable[object]] | None = None,
) -> None:
    """Make one tick of the recovery task, without its random delay by default.

    `after_read` runs between the read of the stalled Procrastinate jobs and the first repair.
    """
    if settings is None:
        settings = JobSchedulerSettings(recovery_max_delay_seconds=0)
    app = App(
        connector=PsycopgConnector(
            conninfo=engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
        )
    )

    async def read_jobs() -> Sequence[StalledJob]:
        stalled_jobs = await read_stalled_jobs(app)
        if after_read is not None:
            await after_read()
        return stalled_jobs

    async with app.open_async():
        await RecoveryTask(
            job_database=JobDatabase(engine, lock_wait_timeout_seconds=settings.lock_wait_timeout_seconds),
            dispatcher=make_dispatcher_with_registry(
                engine,
                make_registry(settings, definitions),
                settings=settings,
                usage_guard=AlwaysGoUsageGuard() if usage_guard is None else usage_guard,
            ),
            job_writer=ProcrastinateJobWriter(),
            change_publisher=ChangePublisher(publishing_hook, timeout_seconds=settings.job_iteration_timeout_seconds),
            settings=settings,
        ).run(read_stalled_jobs=read_jobs, stop_flag=asyncio.Event() if stop_flag is None else stop_flag)
