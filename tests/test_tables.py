"""Tests of the package's tables.

Docs: architecture/migrations.md#the-tables
Docs: architecture/jobs/job-record.md#what-it-holds
"""

import asyncio
import secrets

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from database_rows import insert_job_record
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME, job_records

# ---- Main cases ----


@pytest.mark.main_case
def test_database_time_goes_on_inside_transaction(engine: AsyncEngine):
    async def is_database_time_after_transaction_start():
        async with engine.begin() as connection:
            # A first statement starts the transaction, so the next one runs later than the time that `now()` keeps.
            await connection.execute(select(1))
            return await connection.scalar(select(DATABASE_TIME > func.now()))

    is_later = asyncio.run(is_database_time_after_transaction_start())

    assert is_later is True


# ---- Side cases ----


@pytest.mark.side_case
def test_target_longer_than_index_entry_is_stored(engine: AsyncEngine):
    # Random text, since PostgreSQL would compress a repeated one below the limit of an index entry.
    target = secrets.token_hex(10_000)

    async def insert_and_read():
        await insert_job_record(engine, target=target)
        async with engine.connect() as connection:
            return await connection.scalar(select(job_records.c.target))

    stored_target = asyncio.run(insert_and_read())

    assert stored_target == target


@pytest.mark.side_case
def test_state_versions_made_from_time_are_stored(engine: AsyncEngine):
    state_version = 20261230_120000

    async def insert_and_read():
        await insert_job_record(engine, state_version=state_version, end_saved_state_version=state_version)
        async with engine.connect() as connection:
            return tuple(
                (
                    await connection.execute(select(job_records.c.state_version, job_records.c.end_saved_state_version))
                ).one()
            )

    stored_versions = asyncio.run(insert_and_read())

    assert stored_versions == (state_version, state_version)


# A job definition that works through a dict of its state in order would otherwise leave out or repeat items.
@pytest.mark.side_case
def test_saved_state_keeps_order_of_keys(engine: AsyncEngine):
    # `jsonb` would sort these keys by their length.
    saved_state = {"next_page": 2, "id": 1}

    async def insert_and_read():
        await insert_job_record(engine, saved_state=saved_state)
        async with engine.connect() as connection:
            return await connection.scalar(select(job_records.c.saved_state))

    stored_state = asyncio.run(insert_and_read())

    assert stored_state is not None
    assert list(stored_state.items()) == [("next_page", 2), ("id", 1)]


# A JSON null would look like details that the job definition gave.
@pytest.mark.side_case
def test_end_details_of_none_are_stored_as_sql_null(engine: AsyncEngine):
    async def insert_and_read():
        await insert_job_record(engine, end_details=None)
        async with engine.connect() as connection:
            # A JSON null would also be read back as None, so the database itself checks for an SQL NULL.
            return await connection.scalar(select(job_records.c.end_details.is_(None)))

    is_null = asyncio.run(insert_and_read())

    assert is_null is True
