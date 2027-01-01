"""The package's own transactions, and the checks of a session that a caller hands over.

Docs: architecture/setup.md#sessions-and-transactions
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import psycopg
from sqlalchemy import Text, func, select
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.pool import QueuePool

from procrastinate_iteration.errors import IsolationLevelError, SetupError


class JobDatabase:
    """The database in which the job scheduler keeps its rows, as the host app passed it in."""

    def __init__(self, bind: AsyncEngine | AsyncConnection, *, lock_wait_timeout_seconds: int) -> None:
        """Take the host app's engine, or a test's connection.

        Args:
            bind: The host app's engine, whose isolation level does not matter, or an open connection inside a test's
                outer transaction, whose isolation level is left alone.
            lock_wait_timeout_seconds: How long a statement waits for a lock in a transaction that limits its waits.

        Raises:
            SetupError: Its dialect is not PostgreSQL with Psycopg 3.
        """
        dialect = bind.dialect
        if (dialect.name, dialect.driver) != ("postgresql", "psycopg"):
            raise make_driver_error(f"its dialect is `{dialect.name}+{dialect.driver}`")
        self.session_bind = (
            bind if isinstance(bind, AsyncConnection) else bind.execution_options(isolation_level="READ COMMITTED")
        )
        self.lock_wait_timeout_seconds = lock_wait_timeout_seconds

    @property
    def is_on_test_connection(self) -> bool:
        """Whether the package's commits only end savepoints in the outer transaction of a test."""
        return isinstance(self.session_bind, AsyncConnection)

    @property
    def pool_size(self) -> int | None:
        """How many connections the engine's pool keeps, without its overflow, or None without a fixed size."""
        if isinstance(self.session_bind, AsyncConnection) or not isinstance(self.session_bind.pool, QueuePool):
            return None
        # SQLAlchemy takes 0 as "no limit".
        return self.session_bind.pool.size() or None

    @asynccontextmanager
    async def begin_transaction(self, *, should_limit_lock_waits: bool = False) -> AsyncGenerator[AsyncSession]:
        """Open a transaction of the package on a session of its own.

        It commits at the end of the block, and rolls back when an exception leaves the block, a cancellation
        included. On a test's connection it is a savepoint, so the outer transaction stays open.

        The text of a database error that leaves the block has no values of its statement, since the package logs it.

        Args:
            should_limit_lock_waits: Whether a statement that waits for a lock longer than `lock_wait_timeout_seconds`
                fails. This is for work that something else makes up for. On a test's connection no limit is set, since
                it would stay for the rest of the outer transaction.

        Yields:
            The session. Objects read on it keep their values after the commit.
        """
        try:
            async with (
                AsyncSession(
                    self.session_bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
                ) as session,
                session.begin(),
            ):
                if should_limit_lock_waits and not self.is_on_test_connection:
                    # The last argument makes it end with the transaction, as `SET LOCAL` does.
                    await session.execute(
                        select(func.set_config("lock_timeout", f"{self.lock_wait_timeout_seconds}s", True))
                    )
                yield session
        except StatementError as error:
            error.hide_parameters = True
            raise


async def check_isolation_level(session: AsyncSession) -> None:
    """Check that a caller's session has a transaction, and that it runs at READ COMMITTED.

    The database is asked for the level, since that can also come from a default of the database or of its user. In
    autocommit mode it answers READ COMMITTED too, although every lock then ends with its statement.

    Args:
        session: The caller's session. It begins its transaction here when it has none yet.

    Raises:
        IsolationLevelError: The session is in autocommit mode, or its transaction has another isolation level.
        SetupError: The session's engine uses another driver than Psycopg 3.
    """
    if (await get_psycopg_connection(session)).autocommit:
        raise IsolationLevelError("The caller's session is in autocommit mode, so it has no transaction to join")
    if await session.scalar(select(func.current_setting("transaction_isolation", type_=Text))) != "read committed":
        raise IsolationLevelError("The caller's session does not have the isolation level READ COMMITTED")


async def get_psycopg_connection(session: AsyncSession) -> psycopg.AsyncConnection:
    """Return the connection of the session's transaction, on which Procrastinate defers its jobs.

    Args:
        session: The session. It begins its transaction here when it has none yet.

    Returns:
        Psycopg's own connection. What runs on it commits or rolls back with the session.

    Raises:
        SetupError: The engine uses another driver than Psycopg 3.
    """
    pooled_connection = await (await session.connection()).get_raw_connection()
    driver_connection = pooled_connection.driver_connection
    if not isinstance(driver_connection, psycopg.AsyncConnection):
        raise make_driver_error(f"its connections are of `{type(driver_connection).__module__}`")
    return driver_connection


def make_driver_error(details: str) -> SetupError:
    """Make the error for an engine that does not use Psycopg 3."""
    return SetupError(
        "The engine has to use Psycopg 3, with an address that starts with `postgresql+psycopg://`", details=details
    )
