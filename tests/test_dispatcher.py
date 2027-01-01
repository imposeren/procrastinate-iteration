"""Tests of the dispatcher's runs, with the `check` call and the pending reason.

Docs: architecture/jobs/fairness.md#the-dispatcher
Docs: architecture/jobs/fairness.md#the-pending-reason
Docs: architecture/usage-guard.md#errors-of-a-usage-guard
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import URL, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from typing_extensions import override

from crm_jobs import CheckingUsageGuard, ImportContacts, ImportDeals, ImportInput, ImportState
from database_rows import (
    UNUSED_PROCRASTINATE_JOB_ID,
    insert_permit,
    insert_waiting_job,
    read_database_time,
    read_procrastinate_jobs,
    read_rows_of,
)
from host_code import (
    await_cancelled_task,
    swallow_cancellation_in_host_code,
    wait_for_cancellation_in_host_code,
)
from job_runs import SHORT_USAGE_GUARD_TIME_SETTINGS, make_dispatcher_with_registry, make_registry
from procrastinate_iteration._internal.dispatch import dispatcher
from procrastinate_iteration._internal.dispatch.dispatcher import Dispatcher
from procrastinate_iteration._internal.dispatch.waiting_list import ensure_wake_up
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter
from procrastinate_iteration._internal.storage.tables import job_records, permits, waiting_entries, wake_ups
from procrastinate_iteration.errors import JobSchedulerError
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.testing import AlwaysGoUsageGuard
from procrastinate_iteration.usage_guard import Caller, Go, NotNow, UsageItem
from times import RETRY_AT, WAIT_TIMEOUT_S, FakeClock


class ImportWithFailingIterationItems(ImportContacts):
    name = "import-with-failing-iteration-items"

    @override
    def get_iteration_usage_items(self, state: ImportState, job_input: ImportInput) -> Sequence[UsageItem]:
        raise RuntimeError("the usage items failed")


def make_dispatcher(
    bind: AsyncEngine | AsyncConnection,
    usage_guard: AlwaysGoUsageGuard,
    *,
    settings: JobSchedulerSettings | None = None,
) -> Dispatcher:
    """Make a dispatcher that knows the job definitions of the tests."""
    if settings is None:
        settings = JobSchedulerSettings()
    registry = make_registry(settings, [ImportContacts(), ImportDeals(), ImportWithFailingIterationItems()])
    return make_dispatcher_with_registry(bind, registry, settings=settings, usage_guard=usage_guard)


async def read_pending_reasons(engine: AsyncEngine) -> dict[UUID, tuple[str | None, str | None]]:
    """Return the pending reason and the usage guard's reason of each submitted job, by its ID."""
    return {
        record["id"]: (record["pending_reason"], record["usage_guard_reason"])
        for record in await read_rows_of(engine, job_records)
    }


async def read_dispatched_job_ids(engine: AsyncEngine) -> list[UUID]:
    """Return the IDs of the submitted jobs with a deferred Procrastinate job, in the order of the dispatches."""
    return [
        UUID(procrastinate_job["args"]["job_id"])
        for procrastinate_job in await read_procrastinate_jobs(engine)
        if procrastinate_job["task_name"] == "procrastinate_iteration.run_submitted_job"
    ]


# ---- Main cases ----


@pytest.mark.main_case
def test_go_gives_entry_its_permit(engine: AsyncEngine):
    usage_guard = CheckingUsageGuard(Go())

    async def dispatch_and_read():
        job_id = await insert_waiting_job(
            engine,
            job_definition_name="import-deals",
            tenant="acme",
            kind="latency-sensitive",
            queue="imports",
            job_input={"list_id": "customers", "page_count": 5},
            saved_state={"next_page": 3},
            fencing_token=6,
            pending_reason="usage-guard",
            usage_guard_reason="low-budget",
        )
        await make_dispatcher(engine, usage_guard).run("acme")
        return (
            job_id,
            await read_rows_of(engine, job_records),
            await read_rows_of(engine, waiting_entries),
            await read_rows_of(engine, permits),
            await read_procrastinate_jobs(engine),
        )

    job_id, [record], entries, permit_rows, [procrastinate_job] = asyncio.run(dispatch_and_read())

    assert usage_guard.check_calls == [
        (
            "acme",
            Caller(is_latency_sensitive=True, key=str(job_id)),
            [UsageItem(operation_code="crm.deals_page", count=3)],
        )
    ]
    assert entries == []
    assert permit_rows == [
        {
            "job_id": job_id,
            "tenant": "acme",
            "kind": "latency-sensitive",
            "procrastinate_job_id": procrastinate_job["id"],
            "fencing_token": 7,
        }
    ]
    assert (record["status"], record["fencing_token"]) == ("pending", 7)
    assert (record["pending_reason"], record["usage_guard_reason"]) == ("worker-slot", None)
    assert procrastinate_job["task_name"] == "procrastinate_iteration.run_submitted_job"
    assert procrastinate_job["args"] == {"job_id": str(job_id)}
    assert (procrastinate_job["queue_name"], procrastinate_job["priority"]) == ("imports", 20)


@pytest.mark.main_case
@pytest.mark.parametrize(
    "stored_values",
    [
        pytest.param({"job_definition_name": "import-contacts"}, id="no-usage-items"),
        pytest.param({"job_definition_name": "import-deals", "state_version": 2}, id="state-of-other-version"),
        pytest.param({"job_definition_name": "import-deals", "saved_state": {"next_page": "x"}}, id="refused-state"),
        pytest.param({"job_definition_name": "import-with-failing-iteration-items"}, id="failing-usage-items"),
    ],
)
def test_entry_without_readable_usage_items_is_dispatched_unchecked(engine: AsyncEngine, stored_values: dict[str, Any]):
    usage_guard = CheckingUsageGuard(NotNow(retry_at=RETRY_AT, reason="low-budget"))

    async def dispatch_and_read():
        job_id = await insert_waiting_job(engine, **stored_values)
        await make_dispatcher(engine, usage_guard).run(None)
        return job_id, await read_dispatched_job_ids(engine)

    job_id, dispatched_job_ids = asyncio.run(dispatch_and_read())

    assert dispatched_job_ids == [job_id]
    assert usage_guard.check_calls == []


@pytest.mark.main_case
def test_not_now_postpones_entry_to_retry_time(engine: AsyncEngine):
    usage_guard = CheckingUsageGuard(NotNow(retry_at=RETRY_AT, reason="low-budget"))

    async def dispatch_and_read():
        job_id = await insert_waiting_job(engine, job_definition_name="import-deals", tenant="acme")
        await make_dispatcher(engine, usage_guard).run("acme")
        return (
            job_id,
            await read_rows_of(engine, waiting_entries),
            await read_pending_reasons(engine),
            await read_rows_of(engine, permits),
            await read_rows_of(engine, wake_ups),
            await read_procrastinate_jobs(engine),
        )

    job_id, [entry], pending_reasons, permit_rows, wake_up_rows, [wake_up_job] = asyncio.run(dispatch_and_read())

    assert (entry["job_id"], entry["due_at"]) == (job_id, RETRY_AT)
    assert pending_reasons == {job_id: ("usage-guard", "low-budget")}
    assert permit_rows == []
    assert wake_up_rows == [{"tenant": "acme", "due_at": RETRY_AT, "procrastinate_job_id": wake_up_job["id"]}]
    assert (wake_up_job["task_name"], wake_up_job["args"]) == ("procrastinate_iteration.wake_up", {"tenant": "acme"})
    assert (wake_up_job["queue_name"], wake_up_job["priority"]) == ("procrastinate_iteration.system", 30)
    assert wake_up_job["scheduled_at"] == RETRY_AT


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("answer", "error_text"),
    [
        pytest.param(ConnectionError("its store is away"), "its store is away", id="error"),
        pytest.param(None, "Expected code to be unreachable, but got: None", id="no-answer"),
    ],
)
def test_error_of_check_makes_entry_wait_for_first_retry_delay(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, answer: object, error_text: str
):
    async def dispatch_and_read():
        job_id = await insert_waiting_job(engine, job_definition_name="import-deals", tenant="acme")
        started_at = await read_database_time(engine)
        await make_dispatcher(
            engine, CheckingUsageGuard(answer), settings=JobSchedulerSettings(job_retry_first_delay_seconds=30)
        ).run("acme")
        ended_at = await read_database_time(engine)
        return (
            job_id,
            (started_at, ended_at),
            await read_rows_of(engine, waiting_entries),
            await read_pending_reasons(engine),
            await read_rows_of(engine, wake_ups),
        )

    job_id, (started_at, ended_at), [entry], pending_reasons, [wake_up] = asyncio.run(dispatch_and_read())

    assert started_at < entry["due_at"] - timedelta(seconds=30) < ended_at
    assert pending_reasons == {job_id: ("retry-time", None)}
    assert (wake_up["tenant"], wake_up["due_at"]) == ("acme", entry["due_at"])
    [error_record] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_record.getMessage() == (
        f"The usage guard failed in `check` for the submitted job {job_id} of `import-deals` for the tenant acme"
    )
    assert error_record.exc_info is not None
    assert str(error_record.exc_info[1]) == error_text


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("before_answer", "error_class", "error_text"),
    [
        pytest.param(
            wait_for_cancellation_in_host_code,
            TimeoutError,
            "The usage guard took longer than 0.1 seconds for a call",
            id="over-its-time",
        ),
        pytest.param(
            swallow_cancellation_in_host_code,
            TimeoutError,
            "The usage guard took longer than 0.1 seconds for a call",
            id="over-its-time-with-late-answer",
        ),
        pytest.param(
            await_cancelled_task,
            JobSchedulerError,
            "The usage guard waited for something that was cancelled",
            id="cancelled-task",
        ),
    ],
)
def test_check_that_cannot_answer_is_error_that_holds_up_no_other_entry(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    before_answer: Callable[[], Awaitable[None]],
    error_class: type[Exception],
    error_text: str,
):
    async def dispatch_and_read():
        failing_job_id = await insert_waiting_job(engine, job_definition_name="import-deals", tenant="acme")
        next_job_id = await insert_waiting_job(engine, job_definition_name="import-contacts", tenant="acme")
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await make_dispatcher(
                engine,
                CheckingUsageGuard(Go(), before_answer=before_answer),
                settings=SHORT_USAGE_GUARD_TIME_SETTINGS,
            ).run("acme")
        return failing_job_id, next_job_id, await read_pending_reasons(engine)

    failing_job_id, next_job_id, pending_reasons = asyncio.run(dispatch_and_read())

    assert pending_reasons == {failing_job_id: ("retry-time", None), next_job_id: ("worker-slot", None)}
    [error_record] = [log_record for log_record in caplog.records if log_record.levelno == logging.ERROR]
    assert error_record.getMessage() == (
        f"The usage guard failed in `check` for the submitted job {failing_job_id} of `import-deals` for the tenant"
        " acme"
    )
    assert error_record.exc_info is not None
    assert isinstance(error_record.exc_info[1], error_class)
    assert str(error_record.exc_info[1]) == error_text


@pytest.mark.main_case
def test_run_goes_on_after_entry_whose_transaction_fails(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def dispatch_and_read():
        failing_job_id = await insert_waiting_job(engine, job_definition_name="import-contacts", tenant="acme")
        good_job_id = await insert_waiting_job(engine, job_definition_name="import-contacts", tenant="acme")
        # A permit that should not be there stands in the way of the new one.
        await insert_permit(engine, failing_job_id, procrastinate_job_id=UNUSED_PROCRASTINATE_JOB_ID)
        await make_dispatcher(engine, AlwaysGoUsageGuard()).run("acme")
        return (
            failing_job_id,
            good_job_id,
            await read_dispatched_job_ids(engine),
            await read_rows_of(engine, waiting_entries),
            await read_pending_reasons(engine),
        )

    failing_job_id, good_job_id, dispatched_job_ids, [entry], pending_reasons = asyncio.run(dispatch_and_read())

    assert dispatched_job_ids == [good_job_id]
    assert entry["job_id"] == failing_job_id
    assert pending_reasons == {failing_job_id: (None, None), good_job_id: ("worker-slot", None)}
    assert [log_record.getMessage() for log_record in caplog.records if log_record.levelno == logging.ERROR] == [
        (
            f"The submitted job {failing_job_id} of `import-contacts` for the tenant acme could not be dispatched or"
            " postponed"
        )
    ]


@pytest.mark.main_case
def test_entry_of_unknown_job_definition_is_skipped_with_warning_each_time(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
):
    async def dispatch_twice():
        job_id = await insert_waiting_job(engine, job_definition_name="import-from-newer-release", tenant="acme")
        dispatcher = make_dispatcher(engine, AlwaysGoUsageGuard())
        await dispatcher.run("acme")
        await dispatcher.run("acme")
        return job_id, await read_rows_of(engine, waiting_entries), await read_pending_reasons(engine)

    job_id, [entry], pending_reasons = asyncio.run(dispatch_twice())

    assert entry["job_id"] == job_id
    assert pending_reasons == {job_id: (None, None)}
    warning = (
        "procrastinate_iteration",
        logging.WARNING,
        (
            f"The submitted job {job_id} for the tenant acme is not dispatched here, since this process does not know"
            " its job definition `import-from-newer-release`"
        ),
    )
    assert caplog.record_tuples == [warning, warning]


@pytest.mark.main_case
def test_run_for_tenant_takes_only_its_due_entries(engine: AsyncEngine):
    async def dispatch_and_read():
        due_job_id = await insert_waiting_job(engine, tenant="acme")
        await insert_waiting_job(engine, tenant="acme", due_at=RETRY_AT)
        await insert_waiting_job(engine, tenant="globex")
        await make_dispatcher(engine, AlwaysGoUsageGuard()).run("acme")
        return due_job_id, await read_dispatched_job_ids(engine)

    due_job_id, dispatched_job_ids = asyncio.run(dispatch_and_read())

    assert dispatched_job_ids == [due_job_id]


@pytest.mark.main_case
def test_run_for_all_tenants_reads_every_due_entry_in_parts(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(Dispatcher, "MAX_ENTRIES_PER_READ", 2)
    same_due_at = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    async def dispatch_and_read():
        # The first part stays on the waiting list, and the later ones hold entries with one time.
        for _ in range(2):
            await insert_waiting_job(
                engine, job_definition_name="import-from-newer-release", due_at=same_due_at - timedelta(hours=1)
            )
        due_job_ids: list[UUID] = []
        for tenant in ("acme", "globex", "acme"):
            due_job_ids.append(await insert_waiting_job(engine, tenant=tenant, due_at=same_due_at))
        await make_dispatcher(engine, AlwaysGoUsageGuard()).run(None)
        return due_job_ids, await read_dispatched_job_ids(engine)

    due_job_ids, dispatched_job_ids = asyncio.run(dispatch_and_read())

    # Entries with one time are read in the order of their job IDs, so none is lost or repeated between two parts.
    assert dispatched_job_ids == sorted(due_job_ids)


@pytest.mark.main_case
@pytest.mark.usefixtures("log_debug_lines")
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(Go(), id="go"),
        pytest.param(NotNow(retry_at=RETRY_AT, reason="low-budget"), id="not-now"),
    ],
)
def test_entry_with_locked_job_record_is_left_out(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, answer: Go | NotNow
):
    async def dispatch_beside_lock():
        locked_job_id = await insert_waiting_job(engine, job_definition_name="import-deals", tenant="acme")
        other_job_id = await insert_waiting_job(engine, job_definition_name="import-contacts", tenant="acme")
        entries_before = await read_rows_of(engine, waiting_entries)
        async with AsyncSession(engine) as session:
            await session.execute(select(job_records).where(job_records.c.id == locked_job_id).with_for_update())
            await make_dispatcher(engine, CheckingUsageGuard(answer)).run("acme")
        return (
            locked_job_id,
            other_job_id,
            entries_before,
            await read_rows_of(engine, waiting_entries),
            await read_dispatched_job_ids(engine),
        )

    locked_job_id, other_job_id, entries_before, entries, dispatched_job_ids = asyncio.run(dispatch_beside_lock())

    assert entries == [entry for entry in entries_before if entry["job_id"] == locked_job_id]
    assert dispatched_job_ids == [other_job_id]
    assert [log_record.getMessage() for log_record in caplog.records if log_record.levelno == logging.DEBUG] == [
        (
            f"The submitted job {locked_job_id} of `import-deals` for the tenant acme is not dispatched now, since"
            " another transaction has locked its job record"
        )
    ]


@pytest.mark.main_case
def test_failed_run_after_submit_is_logged_and_not_raised(
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    database_error = ConnectionError("the database is away")
    monkeypatch.setattr(Dispatcher, "run", AsyncMock(side_effect=database_error))

    asyncio.run(make_dispatcher(engine, AlwaysGoUsageGuard()).run_and_log_error("acme", occasion="submit"))

    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.ERROR,
            "The dispatch after a submit for the tenant acme failed. The recovery task makes up for it",
        )
    ]
    [error_record] = caplog.records
    assert error_record.exc_info is not None
    assert error_record.exc_info[1] is database_error


@pytest.mark.main_case
def test_two_runs_at_same_time_dispatch_entry_once(engine: AsyncEngine):
    async def dispatch_twice_at_once():
        job_id = await insert_waiting_job(engine, job_definition_name="import-deals")
        # Both runs have read the entry before either of them claims it.
        both_runs_barrier = asyncio.Barrier(2)
        dispatcher = make_dispatcher(engine, CheckingUsageGuard(Go(), before_answer=both_runs_barrier.wait))
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await asyncio.gather(dispatcher.run(None), dispatcher.run(None))
        return job_id, await read_dispatched_job_ids(engine), await read_rows_of(engine, permits)

    job_id, dispatched_job_ids, [permit] = asyncio.run(dispatch_twice_at_once())

    assert dispatched_job_ids == [job_id]
    assert permit["fencing_token"] == 1


@pytest.mark.main_case
def test_usage_guard_is_asked_while_no_transaction_is_open(engine: AsyncEngine, database_url: URL):
    async def dispatch_with_one_connection():
        # A usage guard that uses the only connection of the pool gets it when the dispatcher holds none.
        small_engine = create_async_engine(database_url, pool_size=1, max_overflow=0, pool_timeout=1)

        async def use_connection():
            async with small_engine.connect() as connection:
                await connection.execute(select(1))

        job_id = await insert_waiting_job(engine, job_definition_name="import-deals")
        await make_dispatcher(small_engine, CheckingUsageGuard(Go(), before_answer=use_connection)).run(None)
        await small_engine.dispose()
        return job_id, await read_dispatched_job_ids(engine)

    job_id, dispatched_job_ids = asyncio.run(dispatch_with_one_connection())

    assert dispatched_job_ids == [job_id]


@pytest.mark.main_case
def test_wake_up_dispatches_due_entry_and_defers_next_wake_up(engine: AsyncEngine):
    async def wake_up_and_read():
        due_job_id = await insert_waiting_job(engine, tenant="acme")
        await insert_waiting_job(engine, tenant="acme", due_at=RETRY_AT)
        async with AsyncSession(engine) as session, session.begin():
            await ensure_wake_up(
                session, ProcrastinateJobWriter(), tenant="acme", due_at=datetime(2026, 1, 1, tzinfo=UTC)
            )
        [running_wake_up] = await read_rows_of(engine, wake_ups)
        await make_dispatcher(engine, AlwaysGoUsageGuard()).run_wake_up(
            "acme", procrastinate_job_id=running_wake_up["procrastinate_job_id"]
        )
        return due_job_id, await read_dispatched_job_ids(engine), await read_rows_of(engine, wake_ups)

    due_job_id, dispatched_job_ids, [next_wake_up] = asyncio.run(wake_up_and_read())

    assert dispatched_job_ids == [due_job_id]
    assert (next_wake_up["tenant"], next_wake_up["due_at"]) == ("acme", RETRY_AT)


@pytest.mark.main_case
def test_repeated_not_now_beside_later_entry_leaves_one_pending_wake_up(engine: AsyncEngine):
    async def wake_up_ten_times():
        now = await read_database_time(engine)
        await insert_waiting_job(engine, tenant="acme", due_at=now + timedelta(hours=1))
        postponed_job_id = await insert_waiting_job(engine, tenant="acme", job_definition_name="import-deals")
        retry_at = now + timedelta(minutes=30)
        dispatcher = make_dispatcher(engine, CheckingUsageGuard(NotNow(retry_at=retry_at, reason="low-budget")))
        await dispatcher.run("acme")
        for _ in range(10):
            [running_wake_up] = await read_rows_of(engine, wake_ups)
            async with engine.begin() as connection:
                # The retry time comes, and a worker begins the wake-up.
                await connection.execute(
                    update(waiting_entries).where(waiting_entries.c.job_id == postponed_job_id).values(due_at=now)
                )
                await connection.execute(
                    text("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = :id"),
                    {"id": running_wake_up["procrastinate_job_id"]},
                )
            await dispatcher.run_wake_up("acme", procrastinate_job_id=running_wake_up["procrastinate_job_id"])
        return retry_at, await read_rows_of(engine, wake_ups), await read_procrastinate_jobs(engine)

    retry_at, [wake_up], procrastinate_jobs = asyncio.run(wake_up_ten_times())

    [pending_job] = [
        procrastinate_job for procrastinate_job in procrastinate_jobs if procrastinate_job["status"] == "todo"
    ]
    assert (pending_job["id"], pending_job["scheduled_at"]) == (wake_up["procrastinate_job_id"], retry_at)


# ---- Side cases ----


# A time in the past would make the dispatcher ask again without a pause, and one that is too far would keep the
# submitted job waiting for good.
@pytest.mark.side_case
@pytest.mark.parametrize(
    ("retry_at", "expected_wait"),
    [
        pytest.param(datetime(2026, 1, 1, tzinfo=UTC), timedelta(seconds=1), id="in-past"),
        pytest.param(datetime.max.replace(tzinfo=UTC), timedelta(days=365), id="too-far"),
    ],
)
def test_retry_time_out_of_bounds_becomes_nearest_allowed_one(
    engine: AsyncEngine, retry_at: datetime, expected_wait: timedelta
):
    usage_guard = CheckingUsageGuard(NotNow(retry_at=retry_at, reason="low-budget"))

    async def dispatch_and_read():
        await insert_waiting_job(engine, job_definition_name="import-deals")
        started_at = await read_database_time(engine)
        await make_dispatcher(engine, usage_guard).run(None)
        ended_at = await read_database_time(engine)
        return started_at, ended_at, await read_rows_of(engine, waiting_entries)

    started_at, ended_at, [entry] = asyncio.run(dispatch_and_read())

    assert started_at < entry["due_at"] - expected_wait < ended_at


@pytest.mark.side_case
def test_reason_of_not_now_has_replacement_for_characters_that_database_refuses(engine: AsyncEngine):
    usage_guard = CheckingUsageGuard(NotNow(retry_at=RETRY_AT, reason="low\x00budget"))

    async def dispatch_and_read():
        job_id = await insert_waiting_job(engine, job_definition_name="import-deals")
        await make_dispatcher(engine, usage_guard).run(None)
        return job_id, await read_pending_reasons(engine)

    job_id, pending_reasons = asyncio.run(dispatch_and_read())

    assert pending_reasons == {job_id: ("usage-guard", "low\ufffdbudget")}


# A worker that stops would otherwise wait for the rest of the run.
@pytest.mark.side_case
def test_cancellation_from_outside_during_check_passes_through(engine: AsyncEngine):
    async def cancel_during_check():
        check_started = asyncio.Event()

        async def note_start_and_wait() -> None:
            check_started.set()
            await asyncio.Event().wait()

        job_id = await insert_waiting_job(engine, job_definition_name="import-deals")
        run_task = asyncio.create_task(
            make_dispatcher(engine, CheckingUsageGuard(Go(), before_answer=note_start_and_wait)).run(None)
        )
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await check_started.wait()
            run_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run_task
        return job_id, await read_pending_reasons(engine)

    job_id, pending_reasons = asyncio.run(cancel_during_check())

    assert pending_reasons == {job_id: (None, None)}


@pytest.mark.side_case
def test_entry_of_unknown_kind_is_skipped_with_warning(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    async def dispatch_and_read():
        unknown_job_id = await insert_waiting_job(
            engine, job_definition_name="import-contacts", tenant="acme", kind="from-newer-release"
        )
        known_job_id = await insert_waiting_job(engine, job_definition_name="import-contacts", tenant="acme")
        await make_dispatcher(engine, AlwaysGoUsageGuard()).run("acme")
        return (
            unknown_job_id,
            known_job_id,
            await read_rows_of(engine, waiting_entries),
            await read_dispatched_job_ids(engine),
        )

    unknown_job_id, known_job_id, [entry], dispatched_job_ids = asyncio.run(dispatch_and_read())

    assert entry["job_id"] == unknown_job_id
    assert dispatched_job_ids == [known_job_id]
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.WARNING,
            (
                f"The submitted job {unknown_job_id} of `import-contacts` for the tenant acme is not dispatched here,"
                " since this process does not know its kind `from-newer-release`"
            ),
        )
    ]


# Entries that stay on the waiting list would otherwise use up the maximum of every run.
@pytest.mark.side_case
def test_run_ends_at_maximum_without_counting_unknown_job_definitions(engine: AsyncEngine):
    async def dispatch_and_read():
        due_at = await read_database_time(engine)
        await insert_waiting_job(
            engine, job_definition_name="import-from-newer-release", due_at=due_at - timedelta(hours=1)
        )
        due_job_ids: list[UUID] = []
        for _ in range(3):
            due_job_ids.append(await insert_waiting_job(engine, due_at=due_at))
        await make_dispatcher(engine, AlwaysGoUsageGuard()).run(None, max_entries_count=2)
        return due_job_ids, await read_dispatched_job_ids(engine)

    due_job_ids, dispatched_job_ids = asyncio.run(dispatch_and_read())

    # Entries with one time are read in the order of their job IDs.
    assert dispatched_job_ids == sorted(due_job_ids)[:2]


# An entry that fails each time would otherwise use up the maximum of every run.
@pytest.mark.side_case
def test_failed_entry_does_not_count_toward_maximum(engine: AsyncEngine):
    async def dispatch_and_read():
        due_at = await read_database_time(engine)
        failing_job_id = await insert_waiting_job(engine, due_at=due_at - timedelta(hours=1))
        due_job_ids: list[UUID] = []
        for _ in range(2):
            due_job_ids.append(await insert_waiting_job(engine, due_at=due_at))
        # A permit that should not be there stands in the way of the new one.
        await insert_permit(engine, failing_job_id, procrastinate_job_id=UNUSED_PROCRASTINATE_JOB_ID)
        await make_dispatcher(engine, AlwaysGoUsageGuard()).run(None, max_entries_count=1)
        return due_job_ids, await read_dispatched_job_ids(engine)

    due_job_ids, dispatched_job_ids = asyncio.run(dispatch_and_read())

    # Entries with one time are read in the order of their job IDs.
    assert dispatched_job_ids == sorted(due_job_ids)[:1]


@pytest.mark.side_case
def test_run_ends_before_next_entry_when_told_to_stop(engine: AsyncEngine):
    answers = [False, True]

    async def dispatch_and_read():
        due_job_ids: list[UUID] = []
        for _ in range(2):
            due_job_ids.append(await insert_waiting_job(engine))
        await make_dispatcher(engine, AlwaysGoUsageGuard()).run(None, should_stop=lambda: answers.pop(0))
        return due_job_ids, await read_dispatched_job_ids(engine)

    due_job_ids, dispatched_job_ids = asyncio.run(dispatch_and_read())

    assert dispatched_job_ids == due_job_ids[:1]


# The caller of a submit would otherwise wait until the whole waiting list is done.
@pytest.mark.side_case
@pytest.mark.parametrize(
    ("check_duration_s", "dispatched_jobs_count"),
    # The limit is 5 seconds.
    [pytest.param(4.9, 2, id="below-limit"), pytest.param(5, 1, id="at-limit")],
)
def test_run_after_submit_or_yield_begins_no_entry_after_its_time(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, check_duration_s: float, dispatched_jobs_count: int
):
    clock = FakeClock()
    monkeypatch.setattr(dispatcher, "monotonic", clock)

    async def let_time_pass() -> None:
        clock.now_s += check_duration_s

    async def dispatch_and_read():
        due_job_ids: list[UUID] = []
        for _ in range(2):
            due_job_ids.append(await insert_waiting_job(engine, job_definition_name="import-deals"))
        dispatcher = make_dispatcher(engine, CheckingUsageGuard(Go(), before_answer=let_time_pass))
        await dispatcher.run_and_log_error("acme", occasion="submit")
        return due_job_ids, await read_dispatched_job_ids(engine)

    due_job_ids, dispatched_job_ids = asyncio.run(dispatch_and_read())

    assert dispatched_job_ids == due_job_ids[:dispatched_jobs_count]


# The connection belongs to a host app's test, and the run could use it at the same time as the test.
@pytest.mark.side_case
def test_run_after_submit_or_yield_does_nothing_on_connection(engine: AsyncEngine):
    async def dispatch_on_connection():
        await insert_waiting_job(engine, tenant="acme")
        async with engine.connect() as connection, connection.begin():
            await make_dispatcher(connection, AlwaysGoUsageGuard()).run_and_log_error("acme", occasion="submit")
            return (await connection.scalars(select(permits.c.job_id))).all()

    job_ids_of_permits = asyncio.run(dispatch_on_connection())

    assert job_ids_of_permits == []


@pytest.mark.side_case
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(Go(), id="go"),
        pytest.param(NotNow(retry_at=RETRY_AT + timedelta(days=1), reason="low-budget"), id="not-now"),
    ],
)
def test_entry_that_is_no_longer_due_after_check_is_left_alone(engine: AsyncEngine, answer: Go | NotNow):
    async def postpone_entry():
        async with engine.begin() as connection:
            await connection.execute(update(waiting_entries).values(due_at=RETRY_AT))

    async def dispatch_and_read():
        job_id = await insert_waiting_job(engine, job_definition_name="import-deals")
        await make_dispatcher(engine, CheckingUsageGuard(answer, before_answer=postpone_entry)).run(None)
        return (
            job_id,
            await read_rows_of(engine, waiting_entries),
            await read_pending_reasons(engine),
            await read_procrastinate_jobs(engine),
        )

    job_id, [entry], pending_reasons, procrastinate_jobs = asyncio.run(dispatch_and_read())

    assert entry["due_at"] == RETRY_AT
    assert pending_reasons == {job_id: (None, None)}
    assert procrastinate_jobs == []


@pytest.mark.side_case
def test_each_change_of_pending_reason_is_logged(engine: AsyncEngine, caplog: pytest.LogCaptureFixture):
    usage_guard = CheckingUsageGuard(NotNow(retry_at=RETRY_AT, reason="low-budget"))

    async def make_entry_due():
        async with engine.begin() as connection:
            await connection.execute(update(waiting_entries).values(due_at=waiting_entries.c.entered_at))

    async def dispatch_three_times():
        job_id = await insert_waiting_job(engine, job_definition_name="import-deals", tenant="acme")
        dispatcher = make_dispatcher(engine, usage_guard)
        with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
            await dispatcher.run("acme")
            await make_entry_due()
            # The same answer again changes no reason.
            await dispatcher.run("acme")
            await make_entry_due()
            usage_guard.answer = Go()
            await dispatcher.run("acme")
        return job_id

    job_id = asyncio.run(dispatch_three_times())

    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.INFO,
            (
                f"The submitted job {job_id} of `import-deals` for the tenant acme now waits for: usage-guard, with the"
                " reason `low-budget`"
            ),
        ),
        (
            "procrastinate_iteration",
            logging.INFO,
            f"The submitted job {job_id} of `import-deals` for the tenant acme now waits for: worker-slot",
        ),
    ]
