"""The waiting lists: their entries, and the one pending wake-up of each tenant.

A transaction that also needs a job record locks that first, then writes the entry, and then the wake-up.

Docs: architecture/jobs/fairness.md#the-waiting-list
Docs: architecture/jobs/fairness.md#the-dispatcher
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME, waiting_entries, wake_ups
from procrastinate_iteration.definitions import JobKind


async def add_entry(
    session: AsyncSession, *, job_id: UUID, tenant: str, kind: JobKind, entered_at: datetime, due_at: datetime
) -> None:
    """Put a submitted job on its tenant's waiting list, unless it is on it already.

    Args:
        session: The session of the transaction to write in.
        job_id: The submitted job's ID.
        tenant: The submitted job's tenant.
        kind: The submitted job's kind.
        entered_at: The time at which it enters the list.
        due_at: The time before which it is not dispatched. `entered_at` when it does not have to wait.
    """
    await session.execute(
        insert(waiting_entries)
        .values(job_id=job_id, tenant=tenant, kind=kind, entered_at=entered_at, due_at=due_at)
        .on_conflict_do_nothing(index_elements=[waiting_entries.c.job_id])
    )


async def delete_due_entry(session: AsyncSession, job_id: UUID) -> bool:
    """Take a submitted job off its waiting list if its time has come.

    Args:
        session: The session of the transaction, which holds the lock on the job record.
        job_id: The submitted job's ID.

    Returns:
        Whether there was such an entry.
    """
    return (
        await session.scalar(
            delete(waiting_entries).where(make_due_condition(job_id)).returning(waiting_entries.c.job_id)
        )
        is not None
    )


async def postpone_due_entry(
    session: AsyncSession, job_writer: ProcrastinateJobWriter, *, job_id: UUID, due_at: ColumnElement[datetime]
) -> bool:
    """Give an entry whose time has come a later time, with a wake-up for it.

    Args:
        session: The session of the transaction, which holds the lock on the job record.
        job_writer: Defers the wake-up.
        job_id: The submitted job's ID.
        due_at: The new time, which the database works out.

    Returns:
        Whether there was such an entry.
    """
    postponed_entry = (
        await session.execute(
            update(waiting_entries)
            .where(make_due_condition(job_id))
            .values(due_at=due_at)
            .returning(waiting_entries.c.tenant, waiting_entries.c.due_at)
        )
    ).one_or_none()
    if postponed_entry is None:
        return False
    await ensure_wake_up(session, job_writer, tenant=postponed_entry.tenant, due_at=postponed_entry.due_at)
    return True


async def ensure_wake_up(
    session: AsyncSession, job_writer: ProcrastinateJobWriter, *, tenant: str, due_at: datetime
) -> None:
    """Make sure that the tenant has a pending wake-up at the time or before it.

    The tenant's row stays locked until the transaction ends, also when its wake-up is early enough. So a wake-up that
    runs meanwhile waits, and then sees the entry that the transaction wrote.

    Args:
        session: The session of the transaction that wrote the entry with this time.
        job_writer: Defers the wake-up.
        tenant: The tenant.
        due_at: The time of the entry.
    """
    wake_up_insert = insert(wake_ups).values(tenant=tenant, due_at=due_at)
    # PostgreSQL locks the row in the way also when the `WHERE` is false.
    written_tenant = await session.scalar(
        wake_up_insert.on_conflict_do_update(
            index_elements=[wake_ups.c.tenant],
            set_={"due_at": wake_up_insert.excluded.due_at, "procrastinate_job_id": None},
            where=wake_ups.c.due_at > wake_up_insert.excluded.due_at,
        ).returning(wake_ups.c.tenant)
    )
    if written_tenant is None:
        return
    procrastinate_job_id = await job_writer.defer_wake_up(session, tenant=tenant, due_at=due_at)
    await session.execute(
        update(wake_ups).where(wake_ups.c.tenant == tenant).values(procrastinate_job_id=procrastinate_job_id)
    )


async def delete_wake_up(session: AsyncSession, *, tenant: str, procrastinate_job_id: int) -> None:
    """Forget a wake-up that runs or will not run any more, so that a later entry gets one of its own.

    Args:
        session: The session of the transaction to write in. For a wake-up that runs, it commits before the
            dispatcher does.
        tenant: The tenant.
        procrastinate_job_id: The Procrastinate job of the wake-up. The row of another one stays.
    """
    await session.execute(
        delete(wake_ups).where(wake_ups.c.tenant == tenant, wake_ups.c.procrastinate_job_id == procrastinate_job_id)
    )


async def ensure_next_wake_up(
    session: AsyncSession, job_writer: ProcrastinateJobWriter, *, tenant: str, dispatch_cutoff: datetime
) -> None:
    """Make sure of a wake-up for the tenant's earliest entry with a time after the given one.

    Args:
        session: The session of the transaction to write in.
        job_writer: Defers the wake-up.
        tenant: The tenant.
        dispatch_cutoff: The time up to which a run of the dispatcher takes the entries. An entry whose time came
            during that run is later than this, and gets a wake-up that is due at once.
    """
    next_due_at = await session.scalar(
        select(func.min(waiting_entries.c.due_at)).where(
            waiting_entries.c.tenant == tenant, waiting_entries.c.due_at > dispatch_cutoff
        )
    )
    if next_due_at is not None:
        await ensure_wake_up(session, job_writer, tenant=tenant, due_at=next_due_at)


def make_due_condition(job_id: UUID) -> ColumnElement[bool]:
    """Return the condition for the entry of a submitted job whose time has come."""
    return and_(waiting_entries.c.job_id == job_id, waiting_entries.c.due_at <= DATABASE_TIME)
