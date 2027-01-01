"""Tests of the entries on the waiting lists, and of the one pending wake-up of each tenant.

Docs: architecture/jobs/fairness.md#the-waiting-list
Docs: architecture/jobs/fairness.md#the-dispatcher
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from database_rows import (
    insert_job_record,
    insert_waiting_job,
    read_database_time,
    read_procrastinate_jobs,
    read_rows_of,
    wait_for_waiting_lock,
)
from procrastinate_iteration._internal.dispatch.waiting_list import (
    add_entry,
    delete_wake_up,
    ensure_next_wake_up,
    ensure_wake_up,
)
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter
from procrastinate_iteration._internal.storage.tables import waiting_entries, wake_ups
from procrastinate_iteration.definitions import JobKind


async def commit_wake_up(engine: AsyncEngine, *, tenant: str, due_at: datetime) -> None:
    async with AsyncSession(engine) as session, session.begin():
        await ensure_wake_up(session, ProcrastinateJobWriter(), tenant=tenant, due_at=due_at)


async def replace_wake_up_and_commit(
    engine: AsyncEngine, *, tenant: str, procrastinate_job_id: int, run_began_at: datetime
) -> None:
    """Do both transactions of a wake-up, without the dispatcher's run between them."""
    async with AsyncSession(engine) as session, session.begin():
        await delete_wake_up(session, tenant=tenant, procrastinate_job_id=procrastinate_job_id)
    async with AsyncSession(engine) as session, session.begin():
        await ensure_next_wake_up(session, ProcrastinateJobWriter(), tenant=tenant, dispatch_cutoff=run_began_at)


# ---- Main cases ----


@pytest.mark.main_case
def test_second_entry_of_submitted_job_changes_nothing(engine: AsyncEngine):
    first_entry_time = datetime(2026, 12, 30, 11, 0, tzinfo=UTC)
    second_entry_time = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

    async def add_twice():
        job_id = await insert_job_record(engine, tenant="acme", kind="latency-sensitive")
        for entry_time in (first_entry_time, second_entry_time):
            async with AsyncSession(engine) as session, session.begin():
                await add_entry(
                    session,
                    job_id=job_id,
                    tenant="acme",
                    kind=JobKind.LATENCY_SENSITIVE,
                    entered_at=entry_time,
                    due_at=entry_time,
                )
        return job_id, await read_rows_of(engine, waiting_entries)

    job_id, entries = asyncio.run(add_twice())

    assert entries == [
        {
            "job_id": job_id,
            "tenant": "acme",
            "kind": "latency-sensitive",
            "entered_at": first_entry_time,
            "due_at": first_entry_time,
        }
    ]


@pytest.mark.main_case
def test_pending_wake_up_that_is_too_late_is_replaced(engine: AsyncEngine):
    late_due_at = datetime(2027, 1, 1, 13, 0, tzinfo=UTC)
    early_due_at = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)

    async def write_twice():
        await commit_wake_up(engine, tenant="acme", due_at=late_due_at)
        await commit_wake_up(engine, tenant="acme", due_at=early_due_at)
        return await read_rows_of(engine, wake_ups), await read_procrastinate_jobs(engine)

    wake_up_rows, [_, early_procrastinate_job] = asyncio.run(write_twice())

    assert wake_up_rows == [
        {"tenant": "acme", "due_at": early_due_at, "procrastinate_job_id": early_procrastinate_job["id"]}
    ]
    assert early_procrastinate_job["scheduled_at"] == early_due_at


@pytest.mark.main_case
def test_running_wake_up_is_replaced_by_one_for_earliest_later_entry(engine: AsyncEngine):
    async def replace_and_read():
        now = await read_database_time(engine)
        await commit_wake_up(engine, tenant="acme", due_at=now)
        [running_wake_up] = await read_rows_of(engine, wake_ups)
        await insert_waiting_job(engine, tenant="acme", due_at=now - timedelta(hours=1))
        await insert_waiting_job(engine, tenant="acme", due_at=now + timedelta(hours=3))
        await insert_waiting_job(engine, tenant="acme", due_at=now + timedelta(hours=2))
        await insert_waiting_job(engine, tenant="globex", due_at=now + timedelta(hours=1))
        await replace_wake_up_and_commit(
            engine,
            tenant="acme",
            procrastinate_job_id=running_wake_up["procrastinate_job_id"],
            run_began_at=now,
        )
        return now, await read_rows_of(engine, wake_ups), await read_procrastinate_jobs(engine)

    now, wake_up_rows, [_, next_procrastinate_job] = asyncio.run(replace_and_read())

    assert wake_up_rows == [
        {
            "tenant": "acme",
            "due_at": now + timedelta(hours=2),
            "procrastinate_job_id": next_procrastinate_job["id"],
        }
    ]


@pytest.mark.main_case
def test_entry_whose_time_came_during_run_gets_wake_up_due_at_once(engine: AsyncEngine):
    async def ensure_and_read():
        now = await read_database_time(engine)
        await insert_waiting_job(engine, tenant="acme", due_at=now)
        async with AsyncSession(engine) as session, session.begin():
            await ensure_next_wake_up(
                session, ProcrastinateJobWriter(), tenant="acme", dispatch_cutoff=now - timedelta(seconds=1)
            )
        return now, await read_rows_of(engine, wake_ups), await read_procrastinate_jobs(engine)

    now, wake_up_rows, [procrastinate_job] = asyncio.run(ensure_and_read())

    assert wake_up_rows == [{"tenant": "acme", "due_at": now, "procrastinate_job_id": procrastinate_job["id"]}]


@pytest.mark.main_case
def test_replaced_wake_up_that_runs_late_leaves_pending_one(engine: AsyncEngine):
    pending_due_at = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)

    async def run_replaced_wake_up():
        await commit_wake_up(engine, tenant="acme", due_at=datetime(2027, 1, 1, 13, 0, tzinfo=UTC))
        [replaced_wake_up] = await read_rows_of(engine, wake_ups)
        await commit_wake_up(engine, tenant="acme", due_at=pending_due_at)
        await replace_wake_up_and_commit(
            engine,
            tenant="acme",
            procrastinate_job_id=replaced_wake_up["procrastinate_job_id"],
            run_began_at=await read_database_time(engine),
        )
        return await read_rows_of(engine, wake_ups), await read_procrastinate_jobs(engine)

    wake_up_rows, [_, pending_procrastinate_job] = asyncio.run(run_replaced_wake_up())

    assert wake_up_rows == [
        {"tenant": "acme", "due_at": pending_due_at, "procrastinate_job_id": pending_procrastinate_job["id"]}
    ]


@pytest.mark.main_case
def test_entry_written_while_wake_up_runs_keeps_wake_up(engine: AsyncEngine):
    async def write_entry_while_wake_up_runs():
        now = await read_database_time(engine)
        entry_due_at = now + timedelta(hours=1)
        await commit_wake_up(engine, tenant="acme", due_at=now)
        [running_wake_up] = await read_rows_of(engine, wake_ups)
        job_id = await insert_job_record(engine, tenant="acme")
        async with AsyncSession(engine) as session:
            await add_entry(
                session,
                job_id=job_id,
                tenant="acme",
                kind=JobKind.LATENCY_SENSITIVE,
                entered_at=now,
                due_at=entry_due_at,
            )
            # The pending wake-up is early enough, so it stays, although it runs already.
            await ensure_wake_up(session, ProcrastinateJobWriter(), tenant="acme", due_at=entry_due_at)
            wake_up_run = asyncio.create_task(
                replace_wake_up_and_commit(
                    engine,
                    tenant="acme",
                    procrastinate_job_id=running_wake_up["procrastinate_job_id"],
                    run_began_at=now,
                )
            )
            # The run has to wait for the wake-up's row, which this transaction locks, so that it sees the entry only
            # after the commit.
            await wait_for_waiting_lock(engine)
            await session.commit()
        await wake_up_run
        return entry_due_at, await read_rows_of(engine, wake_ups)

    entry_due_at, [wake_up_row] = asyncio.run(write_entry_while_wake_up_runs())

    assert wake_up_row["due_at"] == entry_due_at


# ---- Side cases ----


# Each new entry would otherwise replace the wake-up, and leave one more Procrastinate job behind.
@pytest.mark.side_case
@pytest.mark.parametrize(
    "delay_after_pending", [pytest.param(timedelta(), id="same-time"), pytest.param(timedelta(hours=1), id="later")]
)
def test_pending_wake_up_that_is_early_enough_is_kept(engine: AsyncEngine, delay_after_pending: timedelta):
    pending_due_at = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)

    async def write_twice():
        await commit_wake_up(engine, tenant="acme", due_at=pending_due_at)
        await commit_wake_up(engine, tenant="acme", due_at=pending_due_at + delay_after_pending)
        return await read_rows_of(engine, wake_ups), await read_procrastinate_jobs(engine)

    wake_up_rows, [procrastinate_job] = asyncio.run(write_twice())

    assert wake_up_rows == [
        {"tenant": "acme", "due_at": pending_due_at, "procrastinate_job_id": procrastinate_job["id"]}
    ]


@pytest.mark.side_case
def test_running_wake_up_without_later_entry_leaves_none(engine: AsyncEngine):
    async def replace_and_read():
        now = await read_database_time(engine)
        await commit_wake_up(engine, tenant="acme", due_at=now)
        [running_wake_up] = await read_rows_of(engine, wake_ups)
        await replace_wake_up_and_commit(
            engine,
            tenant="acme",
            procrastinate_job_id=running_wake_up["procrastinate_job_id"],
            run_began_at=now,
        )
        return await read_rows_of(engine, wake_ups)

    wake_up_rows = asyncio.run(replace_and_read())

    assert wake_up_rows == []
