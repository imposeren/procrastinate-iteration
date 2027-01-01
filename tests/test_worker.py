"""Tests of the worker run: its checks, its stop, its end without a stop, and the tasks that it serves.

Docs: architecture/setup.md#a-worker
Docs: architecture/setup.md#a-database-that-cannot-be-used
Docs: architecture/setup.md#allowed-values
Docs: architecture/jobs/stopping-and-cancellation.md#a-worker-that-is-told-to-stop
Docs: architecture/jobs/releases.md#a-retired-or-renamed-job-definition
"""

import asyncio
import logging
import signal
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple, TypeAlias
from unittest.mock import AsyncMock

import psycopg
import pytest
from procrastinate import App, PsycopgConnector
from procrastinate.exceptions import ConnectorException
from procrastinate.jobs import Job, Status
from procrastinate.manager import JobManager
from procrastinate.worker import Worker
from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from crm_jobs import (
    ImportContacts,
    ImportDealsWithSteps,
    ImportInput,
    ImportState,
    ImportWithSteps,
    ReservingUsageGuard,
    SettleOperation,
    finish,
    go_on,
    wait_for_cancellation,
)
from database_rows import (
    insert_job_record,
    insert_job_with_run,
    insert_procrastinate_job,
    insert_waiting_job,
    read_procrastinate_jobs,
    read_rows_of,
    read_rows_of_tables,
    set_procrastinate_status,
)
from job_runs import QUIET_RECOVERY_SCHEDULE, make_job_scheduler, submit_import
from log_lines import get_package_log_lines
from procrastinate_iteration._internal.logger_name import LOGGER_NAME
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter
from procrastinate_iteration._internal.storage.tables import job_records, permits
from procrastinate_iteration._internal.worker import database_check, procrastinate_worker
from procrastinate_iteration._internal.worker.database_check import DatabaseCheck
from procrastinate_iteration.definitions import IterationResult, JobIterationContext
from procrastinate_iteration.errors import (
    DatabaseNotMigratedError,
    DatabaseUnreachableError,
    JobSchedulerError,
    SetupError,
    WorkerEndedError,
)
from procrastinate_iteration.scheduler import JobScheduler
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.usage_guard import RecordedCall
from times import POLL_INTERVAL_S, WAIT_TIMEOUT_S

FinishJob: TypeAlias = Callable[[int, Job, Callable[[], Awaitable[None]]], Awaitable[None]]
"""Takes the place of a write of a job's end.

It gets the number of the try, the job, and the real write.
"""

SECRET_ADDRESS = "postgresql://secret-user:secret-password@127.0.0.1:1/secret-database"
"""An address on which nothing listens.

A text that holds a part of it holds `secret` or `127.0.0.1`.
"""

WORKER_APPLICATION_NAME = "worker-of-test"
"""The name of Procrastinate's connections in PostgreSQL's list of connections."""

WORKER_START_LINE_PART = "Starting worker"
"""A part of the line that Procrastinate logs once its worker has started and handles signals."""


class SchemaRename(NamedTuple):
    """A rename that makes a schema incomplete."""

    statement_template: str
    """The whole statement, with the placeholders `{name}` and `{other_name}`."""

    name: str
    """The name before the rename."""

    other_name: str
    """The name after it."""


PACKAGE_COLUMN_RENAME = SchemaRename(
    "ALTER TABLE procrastinate_iteration_wake_ups RENAME COLUMN {name} TO {other_name}", "due_at", "former_due_at"
)
"""A rename that makes the package's schema incomplete."""

PROCRASTINATE_COLUMN_RENAME = SchemaRename(
    "ALTER TABLE procrastinate_jobs RENAME COLUMN {name} TO {other_name}", "lock_mode", "former_lock_mode"
)
"""A rename that makes Procrastinate's schema incomplete."""


@pytest.fixture
def database_address(database_url: URL) -> str:
    """Return the address of the test database without rows, for Procrastinate."""
    return (
        database_url.set(drivername="postgresql")
        .update_query_dict({"application_name": WORKER_APPLICATION_NAME})
        .render_as_string(hide_password=False)
    )


@pytest.fixture(autouse=True)
def log_every_line(caplog: pytest.LogCaptureFixture) -> None:
    """Keep the lines of Procrastinate too, since tests wait for some of them."""
    caplog.set_level(logging.INFO, logger="procrastinate")
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)


@pytest.fixture(autouse=True)
def fail_on_unhandled_signal() -> Iterator[None]:
    """Let a signal that no worker handles fail the test, and not end the whole test run."""

    def raise_assertion_error(signal_number: int, frame: object) -> None:
        raise AssertionError("No worker handles the signal")

    earlier_handler = signal.signal(signal.SIGTERM, raise_assertion_error)
    yield
    signal.signal(signal.SIGTERM, earlier_handler)


class GatedStep:
    """A job iteration that tells when it has started, and goes on once the test lets it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.may_go_on = asyncio.Event()

    async def __call__(
        self, state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        self.started.set()
        await self.may_go_on.wait()
        return await go_on(state, context)


async def wait_for_line(caplog: pytest.LogCaptureFixture, line_part: str) -> None:
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not any(line_part in log_record.getMessage() for log_record in caplog.records):
            await asyncio.sleep(POLL_INTERVAL_S)


async def wait_for_status(engine: AsyncEngine, status: str) -> None:
    """Return once the only submitted job has the status."""
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while [record["status"] for record in await read_rows_of(engine, job_records)] != [status]:
            await asyncio.sleep(POLL_INTERVAL_S)


async def wait_for_event(event: asyncio.Event) -> None:
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await event.wait()


async def wait_for_end(worker_task: asyncio.Task[None]) -> None:
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await worker_task


async def assert_nothing_is_left(engine: AsyncEngine) -> None:
    """Fail when a task or a connection of a worker run is still there."""
    assert asyncio.all_tasks() == {asyncio.current_task()}
    connections_count_query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = :name AND datname = current_database()"
    )
    # Each count is a transaction of its own, since PostgreSQL shows the same list until the end of a transaction.
    autocommit_engine = engine.execution_options(isolation_level="AUTOCOMMIT")
    async with asyncio.timeout(WAIT_TIMEOUT_S), autocommit_engine.connect() as connection:
        # The server notices a closed connection a little later.
        while await connection.scalar(connections_count_query, {"name": WORKER_APPLICATION_NAME}):
            await asyncio.sleep(POLL_INTERVAL_S)


async def enter_and_run_worker(job_scheduler: JobScheduler) -> None:
    async with job_scheduler, asyncio.timeout(WAIT_TIMEOUT_S):
        await job_scheduler.run_worker()


async def run_worker_until(job_scheduler: JobScheduler, wait: Awaitable[None]) -> None:
    """Run a worker of an entered job scheduler, and stop it with a signal once the wait is over."""
    worker_task = asyncio.create_task(job_scheduler.run_worker())
    await wait
    signal.raise_signal(signal.SIGTERM)
    await wait_for_end(worker_task)


def assert_shows_no_address(error: BaseException) -> None:
    """Fail when an error, or anything chained to it, shows the address.

    Hidden contexts count too.
    """

    def collect_chained_texts(chained_error: BaseException | None) -> list[str]:
        if chained_error is None:
            return []
        return [
            f"{chained_error!r} {chained_error}",
            *collect_chained_texts(chained_error.__cause__),
            *collect_chained_texts(chained_error.__context__),
        ]

    chained_text = " ".join(collect_chained_texts(error))
    assert "secret" not in chained_text
    assert "127.0.0.1" not in chained_text


@asynccontextmanager
async def rename_in_schema(engine: AsyncEngine, *renames: SchemaRename) -> AsyncGenerator[None]:
    """Rename parts of the schema inside the block, and rename them back at its end."""
    async with engine.begin() as connection:
        for statement_template, name, other_name in renames:
            await connection.execute(text(statement_template.format(name=name, other_name=other_name)))
    try:
        yield
    finally:
        async with engine.begin() as connection:
            for statement_template, name, other_name in renames:
                await connection.execute(text(statement_template.format(name=other_name, other_name=name)))


async def add_unknown_argument(engine: AsyncEngine) -> None:
    """Change the deferred Procrastinate jobs into those of a newer release."""
    async with engine.begin() as connection:
        await connection.execute(
            text("""UPDATE procrastinate_jobs SET args = args || '{"from_newer_release": 1}'::jsonb""")
        )


async def defer_wake_up(engine: AsyncEngine) -> None:
    async with AsyncSession(engine) as session, session.begin():
        await ProcrastinateJobWriter().defer_wake_up(session, tenant="acme", due_at=datetime(2026, 1, 1, tzinfo=UTC))


def run_in_other_thread(coroutine: Coroutine[Any, Any, None]) -> None:
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(asyncio.run, coroutine).result()


def make_failing_heartbeat(may_fail: asyncio.Event) -> Callable[[Worker], Coroutine[Any, Any, None]]:
    async def fail_heartbeat(worker: Worker) -> None:
        await may_fail.wait()
        raise ConnectorException("the heartbeat failed")

    return fail_heartbeat


def make_fetch_that_fails_after(may_fail: asyncio.Event) -> Callable[..., Coroutine[Any, Any, Job | None]]:
    """Make a fetch that finds one Procrastinate job, and whose next one fails after the event."""
    fetch_job = JobManager.fetch_job
    fetched_jobs: list[Job] = []

    async def fetch_once_and_fail(job_manager: JobManager, **arguments: Any) -> Job | None:
        if fetched_jobs:
            await may_fail.wait()
            raise ConnectorException from psycopg.OperationalError("the fetch failed")
        fetched_job = await fetch_job(job_manager, **arguments)
        if fetched_job is not None:
            fetched_jobs.append(fetched_job)
        return fetched_job

    return fetch_once_and_fail


async def run_wake_up_with_finish(
    engine: AsyncEngine, database_address: str, finish_job: FinishJob, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, str]:
    """Run a wake-up in a worker whose write of its end is replaced.

    Return the number of the tries of the write, and the status of the wake-up in the end.
    """
    original_finish_job = JobManager.finish_job
    tried_jobs: list[Job] = []

    async def note_try_and_finish(job_manager: JobManager, job: Job, status: Status, delete_job: bool) -> None:
        tried_jobs.append(job)

        async def write_end() -> None:
            await original_finish_job(job_manager, job=job, status=status, delete_job=delete_job)

        await finish_job(len(tried_jobs), job, write_end)

    async def wait_for_first_try() -> None:
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not tried_jobs:
                await asyncio.sleep(POLL_INTERVAL_S)

    monkeypatch.setattr(JobManager, "finish_job", note_try_and_finish)
    monkeypatch.setattr(procrastinate_worker, "FINISH_RETRY_DELAYS_S", (0, 0, 0))
    await defer_wake_up(engine)
    async with make_job_scheduler(engine, database_address=database_address) as job_scheduler:
        # A stopping worker waits for the write.
        await run_worker_until(job_scheduler, wait_for_first_try())
    [procrastinate_job] = await read_procrastinate_jobs(engine)
    return len(tried_jobs), procrastinate_job["status"]


# ---- Main cases ----


@pytest.mark.main_case
def test_unreadable_database_address_is_refused_without_showing_it(engine: AsyncEngine):
    # The form that SQLAlchemy reads
    unreadable_address = SECRET_ADDRESS.replace("postgresql://", "postgresql+psycopg://")

    with pytest.raises(SetupError) as error_info:
        asyncio.run(enter_and_run_worker(make_job_scheduler(engine, database_address=unreadable_address)))

    assert str(error_info.value) == (
        "The `database_address` cannot be read. It has to be a `libpq` URI or connection string, such as"
        " `postgresql://user@host/database`"
    )
    assert_shows_no_address(error_info.value)


@pytest.mark.main_case
@pytest.mark.parametrize("unreachable_side", ["address", "engine"])
def test_unreachable_database_is_named_by_error_class_only(
    engine: AsyncEngine, database_address: str, unreachable_side: Literal["address", "engine"]
):
    if unreachable_side == "address":
        job_scheduler = make_job_scheduler(engine, database_address=SECRET_ADDRESS)
    else:
        job_scheduler = make_job_scheduler(
            create_async_engine(make_url(SECRET_ADDRESS).set(drivername="postgresql+psycopg"), poolclass=NullPool),
            database_address=database_address,
        )

    with pytest.raises(DatabaseUnreachableError) as error_info:
        asyncio.run(enter_and_run_worker(job_scheduler))

    assert (
        str(error_info.value) == "The database cannot be reached or refused the check (error class: OperationalError)"
    )
    assert_shows_no_address(error_info.value)


@pytest.mark.main_case
def test_unknown_names_of_unfinished_jobs_are_logged_at_start(
    engine: AsyncEngine, database_address: str, caplog: pytest.LogCaptureFixture
):
    async def start_and_stop():
        for name in ("import-old", "import-old", "import-older", "import-contacts"):
            await insert_job_record(engine, job_definition_name=name)
        await insert_job_record(engine, job_definition_name="import-ended", status="succeeded")
        async with make_job_scheduler(engine, ImportContacts(), database_address=database_address) as job_scheduler:
            await run_worker_until(job_scheduler, wait_for_line(caplog, WORKER_START_LINE_PART))

    asyncio.run(start_and_stop())

    assert get_package_log_lines(caplog) == [
        (
            logging.ERROR,
            (
                "This process does not know the job definition `import-old`, whose submitted jobs have not all ended"
                " (2 left)"
            ),
        ),
        (
            logging.ERROR,
            (
                "This process does not know the job definition `import-older`, whose submitted jobs have not all"
                " ended (1 left)"
            ),
        ),
    ]


@pytest.mark.main_case
def test_wake_up_dispatches_and_its_submitted_job_runs(engine: AsyncEngine, database_address: str):
    async def run_waiting_job():
        await insert_waiting_job(engine, tenant="acme")
        await defer_wake_up(engine)
        await add_unknown_argument(engine)
        async with make_job_scheduler(engine, ImportContacts(), database_address=database_address) as job_scheduler:
            await run_worker_until(job_scheduler, wait_for_status(engine, "succeeded"))
        return await read_procrastinate_jobs(engine)

    procrastinate_jobs = asyncio.run(run_waiting_job())

    assert [(job["task_name"], job["status"]) for job in procrastinate_jobs] == [
        ("procrastinate_iteration.wake_up", "succeeded"),
        ("procrastinate_iteration.run_submitted_job", "succeeded"),
    ]


@pytest.mark.main_case
def test_submitted_job_runs_with_unknown_argument(engine: AsyncEngine, database_address: str):
    async def run_submitted_job():
        async with make_job_scheduler(engine, ImportContacts(), database_address=database_address) as job_scheduler:
            await submit_import(job_scheduler)
            await add_unknown_argument(engine)
            await run_worker_until(job_scheduler, wait_for_status(engine, "succeeded"))

    asyncio.run(run_submitted_job())


@pytest.mark.main_case
def test_worker_of_host_app_on_same_database_runs_only_its_own_jobs(
    engine: AsyncEngine, database_address: str, caplog: pytest.LogCaptureFixture
):
    host_app = App(connector=PsycopgConnector(conninfo=database_address))
    sent_letters: list[str] = []

    @host_app.task(name="crm.send_letter", queue="crm")
    async def send_letter(contact_name: str) -> None:
        sent_letters.append(contact_name)

    async def wait_for_ends_of_all_jobs() -> None:
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while {job["status"] for job in await read_procrastinate_jobs(engine)} & {"todo", "doing"}:
                await asyncio.sleep(POLL_INTERVAL_S)

    async def run_both_workers():
        async with (
            host_app.open_async(),
            make_job_scheduler(engine, ImportContacts(), database_address=database_address) as job_scheduler,
        ):
            host_app_worker_task = asyncio.create_task(
                host_app.run_worker_async(queues=["crm"], install_signal_handlers=False)
            )
            await wait_for_line(caplog, WORKER_START_LINE_PART)
            caplog.clear()
            worker_task = asyncio.create_task(job_scheduler.run_worker())
            await wait_for_line(caplog, WORKER_START_LINE_PART)
            # Each worker could take every job now.
            await send_letter.defer_async(contact_name="Ann")
            await submit_import(job_scheduler)
            await wait_for_ends_of_all_jobs()
            for task in (host_app_worker_task, worker_task):
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await wait_for_end(task)
        return await read_procrastinate_jobs(engine), await read_rows_of(engine, job_records)

    procrastinate_jobs, [record] = asyncio.run(run_both_workers())

    # A worker that takes a job whose task it does not know marks it as failed.
    assert [(job["task_name"], job["queue_name"], job["status"]) for job in procrastinate_jobs] == [
        ("crm.send_letter", "crm", "succeeded"),
        ("procrastinate_iteration.run_submitted_job", "procrastinate_iteration.latency", "succeeded"),
    ]
    assert sent_letters == ["Ann"]
    assert record["status"] == "succeeded"


@pytest.mark.main_case
def test_recovery_tick_of_worker_rescues_submitted_job(engine: AsyncEngine, database_address: str):
    async def run_until_rescued_job_has_ended():
        await insert_job_with_run(engine)
        async with make_job_scheduler(
            engine,
            ImportWithSteps(finish),
            # The last tick before the start of a worker is deferred at once.
            settings=JobSchedulerSettings(recovery_schedule="* * * * *", recovery_max_delay_seconds=0),
            database_address=database_address,
        ) as job_scheduler:
            await run_worker_until(job_scheduler, wait_for_status(engine, "succeeded"))
        return await read_procrastinate_jobs(engine)

    procrastinate_jobs = asyncio.run(run_until_rescued_job_has_ended())

    tick = next(job for job in procrastinate_jobs if job["task_name"] == "procrastinate_iteration.recover")
    assert (tick["queue_name"], tick["priority"], tick["status"]) == (
        "procrastinate_iteration.system",
        30,
        "succeeded",
    )
    assert (tick["lock"], tick["queueing_lock"], list(tick["args"])) == (None, None, ["timestamp"])


@pytest.mark.main_case
@pytest.mark.parametrize("is_first_try_committed", [False, True])
def test_failed_write_of_end_is_tried_again(
    engine: AsyncEngine,
    database_address: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    is_first_try_committed: bool,
):
    async def lose_connection_at_first_try(try_number: int, job: Job, write_end: Callable[[], Awaitable[None]]) -> None:
        if try_number > 1:
            await write_end()
            return
        if is_first_try_committed:
            await write_end()
        raise ConnectorException from psycopg.OperationalError("the connection broke")

    tries_count, status = asyncio.run(
        run_wake_up_with_finish(engine, database_address, lose_connection_at_first_try, monkeypatch)
    )

    assert (tries_count, status) == (2, "succeeded")
    assert [log_record for log_record in caplog.records if log_record.levelno >= logging.ERROR] == []


@pytest.mark.main_case
def test_write_of_end_that_always_fails_is_logged_by_its_classes_only(
    engine: AsyncEngine, database_address: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    failed_job_ids: list[int | None] = []

    async def fail(try_number: int, job: Job, write_end: Callable[[], Awaitable[None]]) -> None:
        failed_job_ids.append(job.id)
        raise ConnectorException from psycopg.OperationalError('connection to server at "127.0.0.1" failed')

    tries_count, status = asyncio.run(run_wake_up_with_finish(engine, database_address, fail, monkeypatch))

    assert (tries_count, status) == (4, "doing")
    [error_line] = [log_record for log_record in caplog.records if log_record.name == LOGGER_NAME]
    assert (error_line.levelno, error_line.getMessage()) == (
        logging.ERROR,
        (
            f"The end of the Procrastinate job {failed_job_ids[0]} could not be written. The classes of the error:"
            " ConnectorException, OperationalError"
        ),
    )
    assert error_line.exc_info is None


@pytest.mark.main_case
@pytest.mark.parametrize(
    "stop_signals",
    [
        pytest.param([signal.SIGINT], id="sigint"),
        pytest.param([signal.SIGTERM, signal.SIGTERM], id="two-signals"),
    ],
)
def test_job_iteration_finishes_after_stop_signal_and_next_worker_goes_on(
    engine: AsyncEngine,
    database_address: str,
    caplog: pytest.LogCaptureFixture,
    stop_signals: list[signal.Signals],
):
    async def stop_and_run_again():
        step = GatedStep()
        definition = ImportWithSteps(step, finish)
        async with make_job_scheduler(engine, definition, database_address=database_address) as job_scheduler:
            await submit_import(job_scheduler, definition_class=ImportWithSteps)
            first_worker_task = asyncio.create_task(job_scheduler.run_worker())
            await wait_for_event(step.started)
            for stop_signal in stop_signals:
                signal.raise_signal(stop_signal)
            await wait_for_line(caplog, "Stop requested")
            step.may_go_on.set()
            await wait_for_end(first_worker_task)
            await assert_nothing_is_left(engine)
            [record_after_stop] = await read_rows_of(engine, job_records)

            await run_worker_until(job_scheduler, wait_for_status(engine, "succeeded"))
        return definition.received_states, record_after_stop, await read_rows_of(engine, job_records)

    received_states, record_after_stop, [record] = asyncio.run(stop_and_run_again())

    assert (record_after_stop["status"], record_after_stop["last_error_kind"]) == ("pending", None)
    assert (record_after_stop["saved_state"], record_after_stop["finished_iterations_count"]) == ({"next_page": 2}, 1)
    assert [state.next_page for state in received_states] == [1, 2]
    assert record["procrastinate_jobs_count"] == 2


@pytest.mark.main_case
def test_job_iteration_that_outlasts_graceful_timeout_is_aborted(engine: AsyncEngine, database_address: str):
    usage_guard = ReservingUsageGuard()

    async def stop_during_long_job_iteration():
        started = asyncio.Event()

        async def call_and_wait(
            state: ImportState, context: JobIterationContext[ImportInput]
        ) -> IterationResult[ImportState]:
            with context.call_recorder.record("crm.deals_page"):
                pass
            started.set()
            return await wait_for_cancellation(state, context)

        async with make_job_scheduler(
            engine,
            ImportDealsWithSteps(call_and_wait),
            usage_guard=usage_guard,
            # The check of the settings asks for a longer time than the one of a job iteration.
            settings=JobSchedulerSettings(recovery_schedule=QUIET_RECOVERY_SCHEDULE).model_copy(
                update={"worker_shutdown_timeout_seconds": 0}
            ),
            database_address=database_address,
        ) as job_scheduler:
            await submit_import(job_scheduler, definition_class=ImportDealsWithSteps)
            worker_task = asyncio.create_task(job_scheduler.run_worker())
            await wait_for_event(started)
            rows_before = await read_rows_of_tables(engine, job_records, permits)
            signal.raise_signal(signal.SIGTERM)
            await wait_for_end(worker_task)
        rows_after = await read_rows_of_tables(engine, job_records, permits)
        return rows_before, rows_after, await read_procrastinate_jobs(engine)

    rows_before, rows_after, [procrastinate_job] = asyncio.run(stop_during_long_job_iteration())

    assert usage_guard.operations[-1] == SettleOperation(
        reservation=ReservingUsageGuard.DEFAULT_RESERVATION, calls=(RecordedCall(operation_code="crm.deals_page"),)
    )
    assert rows_after == rows_before
    [[record], _] = rows_after
    assert record["status"] == "running"
    assert procrastinate_job["status"] == "aborted"


@pytest.mark.main_case
@pytest.mark.parametrize(
    "run",
    [
        pytest.param(asyncio.run, id="main-thread"),
        # The event loop takes no signal handlers there.
        pytest.param(run_in_other_thread, id="other-thread"),
    ],
)
def test_cancellation_stops_worker_as_signal_does(
    engine: AsyncEngine,
    database_address: str,
    caplog: pytest.LogCaptureFixture,
    run: Callable[[Coroutine[Any, Any, None]], None],
):
    async def cancel_worker():
        step = GatedStep()
        async with make_job_scheduler(
            engine, ImportWithSteps(step), database_address=database_address
        ) as job_scheduler:
            await submit_import(job_scheduler, definition_class=ImportWithSteps)
            worker_task = asyncio.create_task(job_scheduler.run_worker())
            await wait_for_event(step.started)
            worker_task.cancel()
            await wait_for_line(caplog, "Stop requested")
            # A second one changes nothing.
            worker_task.cancel()
            step.may_go_on.set()
            with pytest.raises(asyncio.CancelledError):
                await wait_for_end(worker_task)
            await assert_nothing_is_left(engine)
        [record] = await read_rows_of(engine, job_records)
        assert (record["status"], record["last_error_kind"]) == ("pending", None)
        assert (record["saved_state"], record["finished_iterations_count"]) == ({"next_page": 2}, 1)

    run(cancel_worker())


@pytest.mark.main_case
@pytest.mark.parametrize("failing_part", ["heartbeat", "fetch"])
def test_worker_that_ends_by_itself_lets_submitted_job_yield_and_raises(
    engine: AsyncEngine,
    database_address: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    failing_part: Literal["heartbeat", "fetch"],
):
    async def lose_worker():
        step = GatedStep()
        if failing_part == "heartbeat":
            monkeypatch.setattr(Worker, "_update_heartbeat", make_failing_heartbeat(step.started))
        else:
            monkeypatch.setattr(JobManager, "fetch_job", make_fetch_that_fails_after(step.started))
        async with make_job_scheduler(
            engine, ImportWithSteps(step, finish), database_address=database_address
        ) as job_scheduler:
            await submit_import(job_scheduler, definition_class=ImportWithSteps)
            worker_task = asyncio.create_task(job_scheduler.run_worker())
            await wait_for_line(caplog, "Waiting for job to finish")
            step.may_go_on.set()
            with pytest.raises(WorkerEndedError) as error_info:
                await wait_for_end(worker_task)
            await assert_nothing_is_left(engine)
        return error_info.value, await read_rows_of(engine, job_records), await read_procrastinate_jobs(engine)

    error, [record], procrastinate_jobs = asyncio.run(lose_worker())

    assert str(error) == "The worker ended without a stop signal"
    # Procrastinate's worker ends without raising here, so there is no error to chain. A hidden context could show the
    # database address.
    assert (error.__cause__, error.__context__) == (None, None)
    assert (record["status"], record["saved_state"]) == ("pending", {"next_page": 2})
    # The second one is of the dispatch after the yield.
    assert [job["status"] for job in procrastinate_jobs] == ["succeeded", "todo"]


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("database_error", "error_class_names"),
    [
        pytest.param(
            psycopg.OperationalError('connection to server at "127.0.0.1", user "secret-user" failed'),
            "ConnectorException, OperationalError",
            id="error-of-psycopg",
        ),
        # Such as a failed lookup of the host name
        pytest.param(
            OSError("[Errno -2] Name or service not known: secret-host"), "ConnectorException, OSError", id="os-error"
        ),
    ],
)
def test_database_error_of_worker_is_logged_by_its_classes_only(
    engine: AsyncEngine,
    database_address: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    database_error: Exception,
    error_class_names: str,
):
    # As Procrastinate wraps it
    worker_error = ConnectorException()
    worker_error.__cause__ = database_error
    monkeypatch.setattr(JobManager, "fetch_job", AsyncMock(side_effect=worker_error))

    with pytest.raises(JobSchedulerError) as error_info:
        asyncio.run(enter_and_run_worker(make_job_scheduler(engine, database_address=database_address)))

    assert isinstance(error_info.value, WorkerEndedError)
    assert_shows_no_address(error_info.value)
    [warning_line] = [log_record for log_record in caplog.records if log_record.name == LOGGER_NAME]
    assert (warning_line.levelno, warning_line.getMessage()) == (
        logging.WARNING,
        (
            "The worker ended with an error whose text could show the database address. Its classes:"
            f" {error_class_names}"
        ),
    )


# ---- Side cases ----


@pytest.mark.side_case
def test_worker_before_entering_is_refused(engine: AsyncEngine, database_address: str):
    job_scheduler = make_job_scheduler(engine, database_address=database_address)

    with pytest.raises(SetupError) as error_info:
        asyncio.run(job_scheduler.run_worker())

    assert str(error_info.value) == "The job scheduler is not entered yet"


@pytest.mark.side_case
def test_worker_on_connection_is_refused(engine: AsyncEngine, database_address: str):
    async def run_on_connection():
        async with engine.connect() as connection:
            await enter_and_run_worker(make_job_scheduler(connection, database_address=database_address))

    with pytest.raises(SetupError) as error_info:
        asyncio.run(run_on_connection())

    assert str(error_info.value) == "A worker needs a job scheduler that is built on an engine, and not on a connection"


@pytest.mark.side_case
def test_worker_without_database_address_is_refused(engine: AsyncEngine):
    with pytest.raises(SetupError) as error_info:
        asyncio.run(enter_and_run_worker(make_job_scheduler(engine)))

    assert str(error_info.value) == "A worker needs the `database_address` of the job scheduler"


# With too few connections, the worker slots would wait for one another.
@pytest.mark.side_case
def test_worker_slots_have_to_be_below_pool_size(database_url: URL):
    job_scheduler = make_job_scheduler(
        create_async_engine(database_url, pool_size=4, max_overflow=10),
        settings=JobSchedulerSettings(worker_slots=4),
        database_address=SECRET_ADDRESS,
    )

    with pytest.raises(SetupError) as error_info:
        asyncio.run(enter_and_run_worker(job_scheduler))

    assert str(error_info.value) == (
        "`worker_slots` has to be below the size of the engine's pool (4 worker slots, a pool of 4)"
    )


@pytest.mark.side_case
@pytest.mark.parametrize("pool_size", [pytest.param(5, id="larger"), pytest.param(0, id="without-limit")])
def test_worker_slots_below_pool_size_are_accepted(database_url: URL, pool_size: int):
    job_scheduler = make_job_scheduler(
        create_async_engine(database_url, pool_size=pool_size),
        settings=JobSchedulerSettings(worker_slots=4),
        database_address=SECRET_ADDRESS,
    )

    # The next check, which comes after the one of the settings
    with pytest.raises(DatabaseUnreachableError):
        asyncio.run(enter_and_run_worker(job_scheduler))


@pytest.mark.side_case
def test_check_over_its_time_counts_as_unreachable_and_worker_can_run_afterwards(
    engine: AsyncEngine, database_address: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    async def run_twice():
        async with make_job_scheduler(engine, database_address=database_address) as job_scheduler:
            with monkeypatch.context() as patch:
                patch.setattr(DatabaseCheck, "CHECK_TIMEOUT_S", 0)
                with pytest.raises(DatabaseUnreachableError) as error_info:
                    await job_scheduler.run_worker()
            await run_worker_until(job_scheduler, wait_for_line(caplog, WORKER_START_LINE_PART))
        return str(error_info.value)

    error_text = asyncio.run(run_twice())

    assert error_text == "The database cannot be reached or refused the check (error class: TimeoutError)"


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("renames", "incomplete_schema"),
    [
        pytest.param([PACKAGE_COLUMN_RENAME], "procrastinate_iteration", id="column-of-package"),
        pytest.param(
            [
                SchemaRename(
                    "ALTER TABLE {name} RENAME TO {other_name}", "procrastinate_iteration_permits", "former_permits"
                )
            ],
            "procrastinate_iteration",
            id="table-of-package",
        ),
        pytest.param([PROCRASTINATE_COLUMN_RENAME], "procrastinate", id="column-of-procrastinate"),
        pytest.param(
            [
                SchemaRename(
                    "ALTER FUNCTION {name} RENAME TO {other_name}",
                    "procrastinate_update_heartbeat_v1",
                    "former_update_heartbeat",
                )
            ],
            "procrastinate",
            id="function-of-procrastinate",
        ),
        pytest.param(
            [
                SchemaRename(
                    "ALTER TABLE {name} RENAME TO {other_name}",
                    "procrastinate_periodic_defers",
                    "former_periodic_defers",
                )
            ],
            "procrastinate",
            id="table-of-procrastinate",
        ),
        pytest.param(
            [SchemaRename("ALTER TYPE {name} RENAME TO {other_name}", "procrastinate_job_status", "former_job_status")],
            "procrastinate",
            id="type-of-procrastinate",
        ),
        pytest.param([PACKAGE_COLUMN_RENAME, PROCRASTINATE_COLUMN_RENAME], "procrastinate", id="both"),
    ],
)
def test_database_without_part_of_schema_is_not_migrated(
    engine: AsyncEngine, database_address: str, renames: list[SchemaRename], incomplete_schema: str
):
    async def run_without_part():
        async with rename_in_schema(engine, *renames):
            await enter_and_run_worker(make_job_scheduler(engine, database_address=database_address))

    with pytest.raises(DatabaseNotMigratedError) as error_info:
        asyncio.run(run_without_part())

    assert error_info.value.incomplete_schema == incomplete_schema
    assert str(error_info.value) == (
        f"The database lacks a part of the schema that the worker needs (incomplete schema: {incomplete_schema})"
    )
    assert_shows_no_address(error_info.value)


@pytest.mark.side_case
def test_error_after_check_of_schemas_is_named_by_class_of_database(
    engine: AsyncEngine, database_address: str, monkeypatch: pytest.MonkeyPatch
):
    statement_error = ProgrammingError(
        "SELECT 1", None, psycopg.errors.InsufficientPrivilege("permission denied for table secret_table")
    )
    monkeypatch.setattr(database_check, "count_unfinished_jobs", AsyncMock(side_effect=statement_error))

    with pytest.raises(DatabaseUnreachableError) as error_info:
        asyncio.run(enter_and_run_worker(make_job_scheduler(engine, database_address=database_address)))

    assert str(error_info.value) == (
        "The database cannot be reached or refused the check (error class: InsufficientPrivilege)"
    )
    assert_shows_no_address(error_info.value)


# A worker that starts beside a hanging database could otherwise not be stopped.
@pytest.mark.side_case
def test_signal_during_check_ends_run(engine: AsyncEngine):
    async def stop_during_check():
        connected = asyncio.Event()
        writers = []

        async def accept_and_never_answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writers.append(writer)
            connected.set()

        server = await asyncio.start_server(accept_and_never_answer, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with (
            server,
            make_job_scheduler(engine, database_address=f"postgresql://crm@127.0.0.1:{port}/crm") as job_scheduler,
        ):
            await run_worker_until(job_scheduler, wait_for_event(connected))
            for writer in writers:
                writer.close()

    asyncio.run(stop_during_check())


@pytest.mark.side_case
def test_second_run_at_once_is_refused(engine: AsyncEngine, database_address: str, caplog: pytest.LogCaptureFixture):
    async def run_twice_at_once():
        async with make_job_scheduler(engine, database_address=database_address) as job_scheduler:
            worker_task = asyncio.create_task(job_scheduler.run_worker())
            await wait_for_line(caplog, WORKER_START_LINE_PART)
            with pytest.raises(SetupError) as error_info:
                await job_scheduler.run_worker()
            signal.raise_signal(signal.SIGTERM)
            await wait_for_end(worker_task)
        return str(error_info.value)

    error_text = asyncio.run(run_twice_at_once())

    assert error_text == "The job scheduler runs a worker already"


# A wake-up that hangs would otherwise hold its worker slot forever.
@pytest.mark.side_case
def test_wake_up_over_its_time_is_cut(engine: AsyncEngine, database_address: str, caplog: pytest.LogCaptureFixture):
    async def run_wake_up():
        await defer_wake_up(engine)
        async with make_job_scheduler(
            engine,
            # The settings refuse a time of 0, and `model_copy` does not check it.
            settings=JobSchedulerSettings(recovery_schedule=QUIET_RECOVERY_SCHEDULE).model_copy(
                update={"job_single_run_timeout_seconds": 0}
            ),
            database_address=database_address,
        ) as job_scheduler:
            await run_worker_until(job_scheduler, wait_for_line(caplog, "ended with status: Error"))

    asyncio.run(run_wake_up())

    [error_line] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_line.exc_info is not None
    assert error_line.exc_info[0] is TimeoutError


# A tick that hangs would otherwise hold its worker slot forever.
@pytest.mark.side_case
def test_recovery_tick_over_its_time_is_cut(
    engine: AsyncEngine, database_address: str, caplog: pytest.LogCaptureFixture
):
    async def run_tick():
        await insert_procrastinate_job(
            engine,
            task_name="procrastinate_iteration.recover",
            status="todo",
            args={"timestamp": 0, "from_newer_release": 1},
        )
        async with make_job_scheduler(
            engine,
            # The settings refuse a time of 0, and `model_copy` does not check it.
            settings=JobSchedulerSettings(
                recovery_schedule=QUIET_RECOVERY_SCHEDULE, recovery_max_delay_seconds=0
            ).model_copy(update={"job_single_run_timeout_seconds": 0}),
            database_address=database_address,
        ) as job_scheduler:
            await run_worker_until(job_scheduler, wait_for_line(caplog, "ended with status: Error"))
        return await read_procrastinate_jobs(engine)

    [tick] = asyncio.run(run_tick())

    assert tick["status"] == "failed"
    [error_line] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_line.exc_info is not None
    assert error_line.exc_info[0] is TimeoutError


# Such a write can never succeed, so more tries would only hold up the worker.
@pytest.mark.side_case
def test_write_of_end_that_database_refuses_is_not_tried_again(
    engine: AsyncEngine, database_address: str, monkeypatch: pytest.MonkeyPatch
):
    async def finish_after_other_process(try_number: int, job: Job, write_end: Callable[[], Awaitable[None]]) -> None:
        assert job.id is not None
        await set_procrastinate_status(engine, job.id, "failed")
        await write_end()

    tries_count, status = asyncio.run(
        run_wake_up_with_finish(engine, database_address, finish_after_other_process, monkeypatch)
    )

    assert (tries_count, status) == (1, "failed")


# The host app could otherwise not be stopped by a signal after the worker has ended.
@pytest.mark.side_case
def test_signal_handlers_of_process_are_put_back(engine: AsyncEngine):
    def handle_signal(signal_number: int, frame: object) -> None:
        raise AssertionError("No signal is sent")

    earlier_handlers: dict[signal.Signals, Any] = {}
    try:
        for stop_signal in (signal.SIGINT, signal.SIGTERM):
            earlier_handlers[stop_signal] = signal.signal(stop_signal, handle_signal)
        with pytest.raises(DatabaseUnreachableError):
            asyncio.run(enter_and_run_worker(make_job_scheduler(engine, database_address=SECRET_ADDRESS)))
        handlers_afterwards = [signal.getsignal(stop_signal) for stop_signal in earlier_handlers]
    finally:
        for stop_signal, handler in earlier_handlers.items():
            signal.signal(stop_signal, handler)

    assert handlers_afterwards == [handle_signal, handle_signal]


# The host app would otherwise not hear of a signal after the worker has ended.
@pytest.mark.side_case
def test_signal_handler_of_event_loop_is_put_back(engine: AsyncEngine):
    async def run_and_send_signal():
        received_texts = []
        signal_received = asyncio.Event()

        def note_signal(signal_text: str) -> None:
            received_texts.append(signal_text)
            signal_received.set()

        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, note_signal, "of the host app")
        try:
            with pytest.raises(DatabaseUnreachableError):
                await enter_and_run_worker(make_job_scheduler(engine, database_address=SECRET_ADDRESS))
            signal.raise_signal(signal.SIGTERM)
            await wait_for_event(signal_received)
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
        return received_texts

    received_texts = asyncio.run(run_and_send_signal())

    assert received_texts == ["of the host app"]


@pytest.mark.side_case
def test_stop_wins_when_worker_is_ending_by_itself(
    engine: AsyncEngine, database_address: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    async def stop_after_lost_heartbeat():
        step = GatedStep()
        monkeypatch.setattr(Worker, "_update_heartbeat", make_failing_heartbeat(step.started))
        async with make_job_scheduler(
            engine, ImportWithSteps(step), database_address=database_address
        ) as job_scheduler:
            await submit_import(job_scheduler, definition_class=ImportWithSteps)
            worker_task = asyncio.create_task(job_scheduler.run_worker())
            await wait_for_line(caplog, "Side task update_heartbeats failed")
            # The handler runs before a task that wakes up after it.
            signal_handled = asyncio.Event()
            signal.raise_signal(signal.SIGTERM)
            asyncio.get_running_loop().call_later(0, signal_handled.set)
            await wait_for_event(signal_handled)
            step.may_go_on.set()
            await wait_for_end(worker_task)
        return await read_rows_of(engine, job_records)

    [record] = asyncio.run(stop_after_lost_heartbeat())

    assert (record["status"], record["saved_state"]) == ("pending", {"next_page": 2})


# Procrastinate's connections would otherwise stay open in the host app's process.
@pytest.mark.side_case
def test_stop_while_pool_closes_lets_it_close_to_its_end(
    engine: AsyncEngine, database_address: str, monkeypatch: pytest.MonkeyPatch
):
    close_async = App.close_async

    async def cancel_during_close():
        close_started = asyncio.Event()
        close_may_go_on = asyncio.Event()

        async def wait_and_close(app: App) -> None:
            close_started.set()
            await close_may_go_on.wait()
            await close_async(app)

        monkeypatch.setattr(App, "close_async", wait_and_close)
        monkeypatch.setattr(JobManager, "fetch_job", AsyncMock(side_effect=RuntimeError("a bug in the worker")))
        async with make_job_scheduler(engine, database_address=database_address) as job_scheduler:
            worker_task = asyncio.create_task(job_scheduler.run_worker())
            await wait_for_event(close_started)
            worker_task.cancel()
            # The close goes on only after the cancellation has reached it.
            asyncio.get_running_loop().call_later(POLL_INTERVAL_S, close_may_go_on.set)
            with pytest.raises(asyncio.CancelledError):
                await wait_for_end(worker_task)
            await assert_nothing_is_left(engine)

    asyncio.run(cancel_during_close())


@pytest.mark.side_case
def test_signal_in_last_moment_of_run_wins_over_its_error(
    engine: AsyncEngine,
    database_address: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    database_error = DatabaseUnreachableError(error_class_name="OperationalError")

    async def send_signal_and_fail(*arguments: object) -> None:
        signal.raise_signal(signal.SIGTERM)
        raise database_error

    monkeypatch.setattr(DatabaseCheck, "check_and_count_unfinished_jobs", send_signal_and_fail)

    asyncio.run(enter_and_run_worker(make_job_scheduler(engine, database_address=database_address)))

    [error_line] = [log_record for log_record in caplog.records if log_record.name == LOGGER_NAME]
    assert error_line.getMessage() == "An error came up while the worker was stopping"
    assert error_line.exc_info is not None
    assert error_line.exc_info[1] is database_error


@pytest.mark.side_case
def test_error_of_worker_while_it_stops_is_logged(
    engine: AsyncEngine, database_address: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    worker_error = RuntimeError("a bug in the worker")
    monkeypatch.setattr(JobManager, "unregister_worker", AsyncMock(side_effect=worker_error))

    async def start_and_stop():
        async with make_job_scheduler(engine, database_address=database_address) as job_scheduler:
            await run_worker_until(job_scheduler, wait_for_line(caplog, WORKER_START_LINE_PART))

    asyncio.run(start_and_stop())

    [error_line] = [log_record for log_record in caplog.records if log_record.name == LOGGER_NAME]
    assert (error_line.levelno, error_line.getMessage()) == (
        logging.ERROR,
        "An error came up while the worker was stopping",
    )
    assert error_line.exc_info is not None
    assert error_line.exc_info[1] is worker_error


@pytest.mark.side_case
def test_error_of_worker_is_cause_of_its_end(
    engine: AsyncEngine, database_address: str, monkeypatch: pytest.MonkeyPatch
):
    worker_error = RuntimeError("a bug in the worker")
    monkeypatch.setattr(JobManager, "fetch_job", AsyncMock(side_effect=worker_error))

    with pytest.raises(WorkerEndedError) as error_info:
        asyncio.run(enter_and_run_worker(make_job_scheduler(engine, database_address=database_address)))

    assert error_info.value.__cause__ is worker_error
