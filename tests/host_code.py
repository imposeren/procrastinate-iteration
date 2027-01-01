"""The tables of the made-up service `crm`, and the code of its commit steps, publishing hooks and usage guards."""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Mapping
from typing import TypeAlias
from uuid import UUID

from sqlalchemy import BigInteger, Column, Identity, MetaData, Table, Text, UniqueConstraint, insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from database_rows import read_rows_of
from procrastinate_iteration._internal.storage.tables import job_records

HookPart: TypeAlias = Callable[[AsyncSession], Awaitable[object]]
"""What a publishing hook does after it has written its row."""

host_app_metadata = MetaData()

host_app_rows = Table(
    "host_app_rows",
    host_app_metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("text", Text, nullable=False),
)
"""A table of the host app, which commit steps and publishing hooks write to."""

host_app_unique_rows = Table(
    "host_app_unique_rows",
    host_app_metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("text", Text, nullable=False),
    UniqueConstraint("text", deferrable=True, initially="DEFERRED"),
)
"""A table of the host app whose constraint PostgreSQL checks only at the commit."""


class RowWritingHook:
    """A publishing hook that writes a row with what its session sees of the job record, such as `running after 0`."""

    def __init__(self, last_part_by_text: Mapping[str, HookPart] | None = None) -> None:
        """Take what the hook does last, by the text of the row that it has written then."""
        self.last_part_by_text = last_part_by_text or {}
        # The job's ID and its tenant, for each call
        self.calls: list[tuple[UUID, str]] = []

    async def __call__(self, *, job_id: UUID, tenant: str, session: AsyncSession) -> None:
        self.calls.append((job_id, tenant))
        [record] = await session.execute(
            select(job_records.c.status, job_records.c.finished_iterations_count).where(job_records.c.id == job_id)
        )
        row_text = f"{record.status} after {record.finished_iterations_count}"
        await write_host_app_row(session, row_text)
        if row_text in self.last_part_by_text:
            await self.last_part_by_text[row_text](session)


async def write_host_app_row(session: AsyncSession, row_text: str) -> None:
    await session.execute(insert(host_app_rows).values(text=row_text))


async def read_host_app_texts(engine: AsyncEngine) -> list[str]:
    """Return the texts of the host app's committed rows, in the order in which they were written."""
    return [row["text"] for row in await read_rows_of(engine, host_app_rows)]


async def ignore_database_error(session: AsyncSession) -> None:
    """Run a statement that fails, and go on as if nothing had happened."""
    with contextlib.suppress(DBAPIError):
        await run_failing_statement(session)


async def run_failing_statement(session: AsyncSession) -> None:
    await session.execute(text("SELECT 1 / 0"))


async def break_deferred_constraint(session: AsyncSession) -> None:
    """Write two rows of which the commit refuses one."""
    await session.execute(insert(host_app_unique_rows).values([{"text": "same"}, {"text": "same"}]))


async def commit_with_statement(session: AsyncSession) -> None:
    """End the transaction of a session without the session noticing it."""
    await session.execute(text("COMMIT"))


# What a commit step, a publishing hook or a usage guard does, so each takes any arguments


async def wait_for_cancellation_in_host_code(*arguments: object) -> None:
    """Wait until something cancels it, and let the cancellation through."""
    await asyncio.Event().wait()


async def swallow_cancellation_in_host_code(*arguments: object) -> None:
    """Wait until something cancels it, and go on as if nothing had happened."""
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.Event().wait()


async def await_cancelled_task(*arguments: object) -> None:
    """Wait for a task that is cancelled, while nothing cancels the caller itself."""
    task = asyncio.create_task(asyncio.Event().wait())
    task.cancel()
    await task
