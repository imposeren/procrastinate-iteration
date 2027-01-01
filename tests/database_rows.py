"""Rows of the package's tables and of Procrastinate's, and waits for locks on them."""

import asyncio
import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import FromClause, RowMapping, insert, literal, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from crm_jobs import ImportContacts, ImportWithSteps
from procrastinate_iteration._internal.compat import uuid7
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME, job_records, permits, waiting_entries
from times import POLL_INTERVAL_S, WAIT_TIMEOUT_S

LARGEST_BIGINT = 2**63 - 1
"""The largest value of a `bigint` column, so a count that has it cannot go up."""

STALE_HEARTBEAT_AGE = timedelta(hours=1)
"""How old the last heartbeat of a killed worker is."""

UNUSED_PROCRASTINATE_JOB_ID = -1
"""An ID that no job deferred by the dispatcher can get, so its permit never clashes with this one."""


async def insert_job_record(engine: AsyncEngine, **changed_values: object) -> UUID:
    """Insert the job record of a pending import, with other values for some of its columns, and return its ID."""
    job_id = uuid7()
    values: dict[str, object] = {
        "job_definition_name": ImportContacts.name,
        "tenant": "acme",
        "kind": "latency-sensitive",
        "queue": "procrastinate_iteration.latency",
        "target": "customers",
        "is_watched": False,
        "submitted_at": DATABASE_TIME,
        "status": "pending",
        "job_input": {"list_id": "customers", "page_count": 1},
        "saved_state": {"next_page": 1},
        "state_version": 1,
    }
    async with engine.begin() as connection:
        await connection.execute(insert(job_records).values(id=job_id, **(values | changed_values)))
    return job_id


async def insert_permit(engine: AsyncEngine, job_id: UUID, *, procrastinate_job_id: int) -> None:
    """Insert a permit with the tenant, the kind and the fencing token of its job record."""
    async with engine.begin() as connection:
        await connection.execute(
            insert(permits).from_select(
                ["job_id", "tenant", "kind", "procrastinate_job_id", "fencing_token"],
                select(
                    job_records.c.id,
                    job_records.c.tenant,
                    job_records.c.kind,
                    literal(procrastinate_job_id),
                    job_records.c.fencing_token,
                ).where(job_records.c.id == job_id),
            )
        )


async def insert_dispatched_job(engine: AsyncEngine, *, procrastinate_job_id: int, **changed_values: object) -> UUID:
    """Insert the job record of a pending import with steps and its permit, and return its ID.

    `changed_values` are values for columns of the job record, in place of the default ones.
    """
    job_id = await insert_job_record(
        engine,
        **(
            {"job_definition_name": ImportWithSteps.name, "pending_reason": "worker-slot", "fencing_token": 1}
            | changed_values
        ),
    )
    await insert_permit(engine, job_id, procrastinate_job_id=procrastinate_job_id)
    return job_id


async def insert_waiting_job(engine: AsyncEngine, *, due_at: datetime | None = None, **changed_values: object) -> UUID:
    """Insert the job record of a pending import with its entry, due now by default, and return its ID.

    `changed_values` are values for columns of the job record, in place of the default ones.
    """
    job_id = await insert_job_record(engine, **changed_values)
    async with engine.begin() as connection:
        await connection.execute(
            insert(waiting_entries).from_select(
                ["job_id", "tenant", "kind", "entered_at", "due_at"],
                select(
                    job_records.c.id,
                    job_records.c.tenant,
                    job_records.c.kind,
                    job_records.c.submitted_at,
                    job_records.c.submitted_at if due_at is None else literal(due_at),
                ).where(job_records.c.id == job_id),
            )
        )
    return job_id


async def insert_procrastinate_job(
    engine: AsyncEngine,
    *,
    task_name: str,
    status: str = "doing",
    args: Mapping[str, object] | None = None,
    heartbeat_age: timedelta = STALE_HEARTBEAT_AGE,
) -> int:
    """Insert a Procrastinate job with its worker, and return its ID.

    By default it is as a killed worker leaves it.
    """
    async with engine.begin() as connection:
        worker_id = await connection.scalar(
            text("INSERT INTO procrastinate_workers (last_heartbeat) VALUES (now() - :age) RETURNING id"),
            {"age": heartbeat_age},
        )
        return (
            await connection.execute(
                text(
                    "INSERT INTO procrastinate_jobs (queue_name, task_name, args, status, worker_id)"
                    " VALUES ('procrastinate_iteration.latency', :task_name, CAST(:args AS jsonb),"
                    " CAST(:status AS procrastinate_job_status), :worker_id) RETURNING id"
                ),
                {"task_name": task_name, "args": json.dumps(args or {}), "status": status, "worker_id": worker_id},
            )
        ).scalar_one()


async def insert_job_with_run(
    engine: AsyncEngine,
    *,
    procrastinate_status: str = "doing",
    heartbeat_age: timedelta = STALE_HEARTBEAT_AGE,
    **changed_values: object,
) -> tuple[UUID, int]:
    """Insert a running import with steps, its permit and the Procrastinate job that the permit names.

    By default its worker was killed. Return the ID of the submitted job and that of the Procrastinate job.
    `changed_values` are values for columns of the job record, in place of the default ones.
    """
    procrastinate_job_id = await insert_procrastinate_job(
        engine,
        task_name="procrastinate_iteration.run_submitted_job",
        status=procrastinate_status,
        heartbeat_age=heartbeat_age,
    )
    job_id = await insert_dispatched_job(
        engine,
        procrastinate_job_id=procrastinate_job_id,
        **({"status": "running", "pending_reason": None} | changed_values),
    )
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "UPDATE procrastinate_jobs SET args = jsonb_build_object('job_id', CAST(:job_id AS text))"
                " WHERE id = :id"
            ),
            {"job_id": str(job_id), "id": procrastinate_job_id},
        )
    return job_id, procrastinate_job_id


async def set_procrastinate_status(engine: AsyncEngine, procrastinate_job_id: int, status: str) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE procrastinate_jobs SET status = CAST(:status AS procrastinate_job_status) WHERE id = :id"),
            {"status": status, "id": procrastinate_job_id},
        )


async def read_database_time(engine: AsyncEngine) -> datetime:
    async with engine.connect() as connection:
        return (await connection.execute(select(DATABASE_TIME))).scalar_one()


async def read_rows_of(engine: AsyncEngine, table: FromClause) -> Sequence[RowMapping]:
    """Return every row of a table, as another transaction sees it, in the order of the first column."""
    async with engine.connect() as connection:
        return (await connection.execute(select(table).order_by(table.c[0]))).mappings().all()


async def read_rows_of_tables(engine: AsyncEngine, *tables: FromClause) -> list[Sequence[RowMapping]]:
    """Return the rows of each table, in the order of the tables."""
    rows_of_tables: list[Sequence[RowMapping]] = []
    for table in tables:
        rows_of_tables.append(await read_rows_of(engine, table))
    return rows_of_tables


async def read_procrastinate_jobs(engine: AsyncEngine) -> Sequence[RowMapping]:
    """Return Procrastinate's jobs in the order in which they were deferred."""
    async with engine.connect() as connection:
        return (
            (
                await connection.execute(
                    text(
                        "SELECT id, task_name, args, queue_name, priority, scheduled_at, status, lock, queueing_lock"
                        " FROM procrastinate_jobs ORDER BY id"
                    )
                )
            )
            .mappings()
            .all()
        )


async def wait_for_waiting_lock(engine: AsyncEngine) -> None:
    """Return once a transaction of the test's database waits for a lock."""
    waiting_locks_count_query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()"
    )
    async with (
        asyncio.timeout(WAIT_TIMEOUT_S),
        # PostgreSQL shows the list of connections as it was at its first read in the transaction.
        engine.execution_options(isolation_level="AUTOCOMMIT").connect() as connection,
    ):
        while not await connection.scalar(waiting_locks_count_query):
            await asyncio.sleep(POLL_INTERVAL_S)
