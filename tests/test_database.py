"""Tests of the package's own transactions, and of the checks of a caller's session.

Docs: architecture/setup.md#sessions-and-transactions
"""

import asyncio
from collections.abc import Sequence
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import URL, insert, literal, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from procrastinate_iteration._internal.storage.database import (
    JobDatabase,
    check_isolation_level,
    get_psycopg_connection,
)
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME, wake_ups
from procrastinate_iteration.errors import IsolationLevelError, SetupError


async def insert_wake_up(session: AsyncSession, *, tenant: str) -> None:
    await session.execute(insert(wake_ups).values(tenant=tenant, due_at=DATABASE_TIME))


async def read_tenants_of_wake_ups(engine: AsyncEngine) -> Sequence[str]:
    async with engine.connect() as connection:
        return (await connection.scalars(select(wake_ups.c.tenant))).all()


async def read_isolation_level(connection_or_session: AsyncConnection | AsyncSession) -> str | None:
    return await connection_or_session.scalar(text("SELECT current_setting('transaction_isolation')"))


# ---- Main cases ----


@pytest.mark.main_case
def test_error_of_statement_hides_its_values(engine: AsyncEngine):
    async def run_failing_statement():
        async with JobDatabase(engine, lock_wait_timeout_seconds=1).begin_transaction() as session:
            await session.execute(select(literal("page-token-7"), literal(1) / literal(0)))

    with pytest.raises(DBAPIError) as error_info:
        asyncio.run(run_failing_statement())

    error_text = str(error_info.value)
    assert "division by zero" in error_text
    assert "page-token-7" not in error_text


@pytest.mark.main_case
def test_transaction_rolls_back_on_cancellation(engine: AsyncEngine):
    async def cancel_transaction():
        inserted = asyncio.Event()

        async def insert_and_wait():
            async with JobDatabase(engine, lock_wait_timeout_seconds=1).begin_transaction() as session:
                await insert_wake_up(session, tenant="acme")
                inserted.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(insert_and_wait())
        await inserted.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await read_tenants_of_wake_ups(engine)

    tenants = asyncio.run(cancel_transaction())

    assert tenants == []


@pytest.mark.main_case
def test_transaction_runs_at_read_committed_on_stricter_engine(database_url: URL):
    async def read_isolation_levels():
        # One connection, which the package and the host app use in turn
        engine = create_async_engine(database_url, isolation_level="REPEATABLE READ", pool_size=1, max_overflow=0)
        async with JobDatabase(engine, lock_wait_timeout_seconds=1).begin_transaction() as session:
            level_of_package = await read_isolation_level(session)
        async with engine.connect() as connection:
            level_of_host_app = await read_isolation_level(connection)
        await engine.dispose()
        return level_of_package, level_of_host_app

    isolation_levels = asyncio.run(read_isolation_levels())

    assert isolation_levels == ("read committed", "repeatable read")


@pytest.mark.main_case
def test_transaction_on_connection_leaves_outer_transaction_open(engine: AsyncEngine):
    async def run_in_outer_transaction():
        async with engine.connect() as connection:
            outer_transaction = await connection.begin()
            job_database = JobDatabase(connection, lock_wait_timeout_seconds=1)
            async with job_database.begin_transaction() as session:
                await insert_wake_up(session, tenant="acme")
            with pytest.raises(RuntimeError, match="the hook failed"):
                async with job_database.begin_transaction() as session:
                    await insert_wake_up(session, tenant="globex")
                    raise RuntimeError("the hook failed")
            tenants_inside = (await connection.scalars(select(wake_ups.c.tenant))).all()
            await outer_transaction.rollback()
        return tenants_inside, await read_tenants_of_wake_ups(engine)

    tenants_inside, tenants_after_rollback = asyncio.run(run_in_outer_transaction())

    assert (tenants_inside, tenants_after_rollback) == (["acme"], [])


@pytest.mark.main_case
def test_session_with_stricter_default_of_database_is_refused(database_url: URL):
    # SQLAlchemy does not know of this level, as with a default of the database or of its user.
    engine = create_async_engine(
        database_url, connect_args={"options": "-c default_transaction_isolation=serializable"}, poolclass=NullPool
    )

    async def check_session():
        async with AsyncSession(engine) as session:
            await check_isolation_level(session)

    with pytest.raises(IsolationLevelError) as error_info:
        asyncio.run(check_session())

    assert str(error_info.value) == "The caller's session does not have the isolation level READ COMMITTED"


# ---- Side cases ----


# Without the limit, a held lock would stop the dispatcher and the recovery task until it is released. With a limit
# everywhere, writes that nothing makes up for would fail.
@pytest.mark.side_case
@pytest.mark.parametrize(
    ("should_limit_lock_waits", "expected_lock_timeout"),
    [pytest.param(True, "3s", id="limited"), pytest.param(False, "0", id="unlimited")],
)
def test_transaction_limits_lock_waits_only_when_asked_to(
    engine: AsyncEngine, should_limit_lock_waits: bool, expected_lock_timeout: str
):
    async def read_lock_timeout():
        job_database = JobDatabase(engine, lock_wait_timeout_seconds=3)
        async with job_database.begin_transaction(should_limit_lock_waits=should_limit_lock_waits) as session:
            return await session.scalar(text("SHOW lock_timeout"))

    lock_timeout = asyncio.run(read_lock_timeout())

    assert lock_timeout == expected_lock_timeout


# The connection belongs to a host app's test, which chooses the level itself.
@pytest.mark.side_case
def test_transaction_on_connection_keeps_its_isolation_level(engine: AsyncEngine):
    async def read_level_in_outer_transaction():
        async with engine.connect() as connection:
            await connection.execution_options(isolation_level="REPEATABLE READ")
            async with (
                connection.begin(),
                JobDatabase(connection, lock_wait_timeout_seconds=1).begin_transaction() as session,
            ):
                return await read_isolation_level(session)

    isolation_level = asyncio.run(read_level_in_outer_transaction())

    assert isolation_level == "repeatable read"


@pytest.mark.side_case
def test_connection_of_other_driver_is_refused():
    # Psycopg is the only async driver in the test image.
    session = AsyncMock(spec=AsyncSession)
    session.connection.return_value = AsyncMock(spec=AsyncConnection)
    session.connection.return_value.get_raw_connection.return_value = Mock(driver_connection=object())

    with pytest.raises(SetupError) as error_info:
        asyncio.run(get_psycopg_connection(session))

    assert str(error_info.value) == (
        "The engine has to use Psycopg 3, with an address that starts with `postgresql+psycopg://`"
        " (its connections are of `builtins`)"
    )


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("dialect_name", "driver_name"),
    [pytest.param("postgresql", "asyncpg", id="other-driver"), pytest.param("mysql", "psycopg", id="other-database")],
)
def test_bind_of_other_dialect_is_refused(dialect_name: str, driver_name: str):
    # Psycopg is the only async driver in the test image.
    bind = Mock(spec=AsyncEngine)
    bind.dialect.name = dialect_name
    bind.dialect.driver = driver_name

    with pytest.raises(SetupError) as error_info:
        JobDatabase(bind, lock_wait_timeout_seconds=1)

    assert str(error_info.value) == (
        "The engine has to use Psycopg 3, with an address that starts with `postgresql+psycopg://`"
        f" (its dialect is `{dialect_name}+{driver_name}`)"
    )
