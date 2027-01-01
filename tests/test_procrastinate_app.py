"""Tests of the Procrastinate jobs that the package defers and finishes: names, arguments, queues and priority values.

Docs: architecture/jobs/queues-and-priorities.md#queues-and-priority-values
Docs: architecture/migrations.md#the-compatibility-span
"""

import asyncio
from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from database_rows import read_procrastinate_jobs
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter

# ---- Main cases ----


@pytest.mark.main_case
def test_job_of_submitted_job_is_deferred_on_its_queue(engine: AsyncEngine):
    job_id = UUID("019b6e5c-7d00-7000-8000-000000000001")

    async def defer_and_read():
        async with AsyncSession(engine) as session, session.begin():
            procrastinate_job_id = await ProcrastinateJobWriter().defer_submitted_job(
                session, job_id=job_id, queue="imports"
            )
        return procrastinate_job_id, await read_procrastinate_jobs(engine)

    procrastinate_job_id, procrastinate_jobs = asyncio.run(defer_and_read())

    assert procrastinate_jobs == [
        {
            "id": procrastinate_job_id,
            "task_name": "procrastinate_iteration.run_submitted_job",
            "args": {"job_id": "019b6e5c-7d00-7000-8000-000000000001"},
            "queue_name": "imports",
            "priority": 20,
            "scheduled_at": None,
            "status": "todo",
            "lock": None,
            "queueing_lock": None,
        }
    ]


@pytest.mark.main_case
def test_rollback_of_session_drops_deferred_job(engine: AsyncEngine):
    async def defer_and_roll_back():
        async with AsyncSession(engine) as session:
            await ProcrastinateJobWriter().defer_wake_up(
                session, tenant="acme", due_at=datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
            )
            await session.rollback()
        return await read_procrastinate_jobs(engine)

    procrastinate_jobs = asyncio.run(defer_and_roll_back())

    assert procrastinate_jobs == []
