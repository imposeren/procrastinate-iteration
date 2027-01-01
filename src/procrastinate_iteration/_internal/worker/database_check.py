"""The check of the database at the start of a worker run.

Docs: architecture/setup.md#a-worker
Docs: architecture/setup.md#a-database-that-cannot-be-used
"""

import asyncio
import re
from collections.abc import Mapping, Sequence
from typing import ClassVar, Literal

import psycopg
from procrastinate.sql import queries
from psycopg import errors as psycopg_errors
from sqlalchemy import false, select
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from procrastinate_iteration._internal.storage.database import JobDatabase
from procrastinate_iteration._internal.storage.job_records import count_unfinished_jobs
from procrastinate_iteration._internal.storage.tables import metadata
from procrastinate_iteration.errors import DatabaseNotMigratedError, DatabaseUnreachableError


class DatabaseCheck:
    """The check of the database, on both ways to it, before a worker runs."""

    CHECK_TIMEOUT_S: ClassVar[float] = 5
    """The longest time of the whole check, the count of the submitted jobs included."""

    MISSING_PART_ERRORS: ClassVar[tuple[type[psycopg.Error], ...]] = (
        psycopg_errors.UndefinedColumn,
        # A type, such as the one of a status
        psycopg_errors.UndefinedObject,
        psycopg_errors.UndefinedTable,
    )
    """What PostgreSQL answers when a statement names something that the schema lacks."""

    PROCRASTINATE_FUNCTION_NAMES: ClassVar[Sequence[str]] = sorted(
        set(re.findall(r"\bprocrastinate_\w+(?=\()", " ".join(queries.values())))
    )
    """The functions that the queries of the installed Procrastinate call.

    A changed one gets a new number in its name.
    """

    PROCRASTINATE_TABLE_NAMES: ClassVar[Sequence[str]] = (
        "procrastinate_events",
        "procrastinate_jobs",
        "procrastinate_periodic_defers",
        "procrastinate_workers",
    )
    """Every table of Procrastinate 3.12."""

    def __init__(self, database_address: str, job_database: JobDatabase) -> None:
        """Take the two ways to the database.

        Procrastinate gets its connections by the address and the package by the engine, and the two may name different
        databases.

        Args:
            database_address: The address that Procrastinate gets.
            job_database: The package's side.
        """
        self.database_address = database_address
        self.job_database = job_database

    async def check_and_count_unfinished_jobs(self) -> Mapping[str, int]:
        """Check that the database is ready for a worker, then count the unfinished submitted jobs per job definition.

        The database is ready when Procrastinate and the package can both connect to it, and both schemas are complete.
        The count is made here so that it shares the check's time limit and raises the same errors when the database
        goes away after the check.

        Returns:
            The counts of the unfinished submitted jobs by the names of their job definitions.

        Raises:
            DatabaseUnreachableError: A connection failed, the database refused a statement, or the check took too long.
            DatabaseNotMigratedError: A schema lacks something.
        """
        incomplete_schema: Literal["procrastinate", "procrastinate_iteration"] | None = None
        unfinished_jobs_counts: Mapping[str, int] = {}
        error_class_name: str | None = None
        try:
            async with asyncio.timeout(self.CHECK_TIMEOUT_S):
                if not await self.is_procrastinate_schema_complete():
                    incomplete_schema = "procrastinate"
                elif not await self.is_own_schema_complete():
                    incomplete_schema = "procrastinate_iteration"
                else:
                    async with self.job_database.begin_transaction() as session:
                        unfinished_jobs_counts = await count_unfinished_jobs(session)
        except (psycopg.Error, SQLAlchemyError, OSError) as error:
            # SQLAlchemy's own class says less than the one of the database's error that it wraps.
            database_error = error.orig if isinstance(error, DBAPIError) else error
            error_class_name = type(database_error).__name__
        # Psycopg's texts name the host, the port, the user and the database. Raised out here, the error has not even a
        # hidden context with such a text.
        if error_class_name is not None:
            raise DatabaseUnreachableError(error_class_name=error_class_name)
        if incomplete_schema is not None:
            raise DatabaseNotMigratedError(incomplete_schema=incomplete_schema)
        return unfinished_jobs_counts

    async def is_procrastinate_schema_complete(self) -> bool:
        """Return whether Procrastinate's schema has what the installed version needs.

        `App.check_connection_async` looks for the table of the jobs only. This covers that table with each column that
        Procrastinate reads of it, among them the newest one, `lock_mode` of 3.12, each function that its queries call,
        and the names of its other tables. It does not cover the columns of the other tables, triggers, indexes, or a
        function whose body changed under the same name.
        """
        async with await psycopg.AsyncConnection.connect(self.database_address, autocommit=True) as connection:
            try:
                await connection.execute(
                    queries["list_jobs"],
                    {
                        # No job, so it reads no row
                        "ids": [],
                        "queue_name": None,
                        "task_name": None,
                        "status": None,
                        "lock": None,
                        "queueing_lock": None,
                        "worker_id": None,
                    },
                )
            except self.MISSING_PART_ERRORS:
                return False
            cursor = await connection.execute(
                "SELECT count(DISTINCT proname) FROM pg_catalog.pg_proc"
                " WHERE proname = ANY(%s) AND pg_catalog.pg_function_is_visible(oid)",
                [self.PROCRASTINATE_FUNCTION_NAMES],
            )
            if await cursor.fetchone() != (len(self.PROCRASTINATE_FUNCTION_NAMES),):
                return False
            # `to_regclass` gives NULL for a missing table, and `count` leaves NULLs out, so the count is full only when
            # every table is there.
            cursor = await connection.execute(
                "SELECT count(to_regclass(table_name)) FROM unnest(%s::text[]) AS table_name",
                [list(self.PROCRASTINATE_TABLE_NAMES)],
            )
            return await cursor.fetchone() == (len(self.PROCRASTINATE_TABLE_NAMES),)

    async def is_own_schema_complete(self) -> bool:
        """Return whether every table of the package is there with every column, as its statements will find them."""
        try:
            async with self.job_database.begin_transaction() as session:
                for table in metadata.sorted_tables:
                    await session.execute(select(table).where(false()))
        except DBAPIError as error:
            if isinstance(error.orig, self.MISSING_PART_ERRORS):
                return False
            raise
        return True
