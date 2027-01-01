"""The databases of the tests.

An async test is a plain function that gives a coroutine to `asyncio.run`.

Docs: architecture/dev-environment.md#the-test-services
"""

import logging
import os
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from procrastinate.schema import SchemaManager
from psycopg import sql
from sqlalchemy import URL, create_engine, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from host_code import host_app_metadata
from procrastinate_iteration._internal.storage.tables import metadata

ALEMBIC_INI_PATH = Path(__file__).parent / "alembic_project" / "alembic.ini"


def make_alembic_config(database_url: URL) -> Config:
    config = Config(ALEMBIC_INI_PATH)
    config.attributes["database_url"] = database_url
    return config


def make_libpq_address(database_url: URL) -> str:
    return database_url.set(drivername="postgresql").render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def migrated_database_url(worker_id: str) -> URL:
    """Return the address of this test process's own database, made anew with both schemas and the host app's tables.

    A test takes `database_url` instead.
    """
    service_database_url = make_url(os.environ["TEST_DATABASE_URL"]).set(drivername="postgresql+psycopg")
    # Without pytest-xdist's processes, `worker_id` is `master`.
    database_url = service_database_url.set(database=f"{service_database_url.database}_{worker_id}")
    database_identifier = sql.Identifier(str(database_url.database))
    with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as connection:
        # The database outlives a test run.
        connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(database_identifier))
        connection.execute(sql.SQL("CREATE DATABASE {}").format(database_identifier))
    with psycopg.connect(make_libpq_address(database_url)) as connection:
        connection.execute(SchemaManager.get_schema())

    command.upgrade(make_alembic_config(database_url), "procrastinate_iteration@head")
    host_app_metadata.create_all(create_engine(database_url, poolclass=NullPool))
    return database_url


@pytest.fixture
def database_url(migrated_database_url: URL) -> URL:
    """Return the address of the test database with both schemas and no rows, for SQLAlchemy."""
    table_names_sql = sql.SQL(", ").join(
        sql.Identifier(table_name) for table_name in [*metadata.tables, *host_app_metadata.tables]
    )
    with psycopg.connect(make_libpq_address(migrated_database_url)) as connection:
        # CASCADE empties the other tables of Procrastinate too, since they refer to these two.
        connection.execute(
            sql.SQL("TRUNCATE {}, procrastinate_jobs, procrastinate_workers CASCADE").format(table_names_sql)
        )
    return migrated_database_url


@pytest.fixture
def engine(database_url: URL) -> AsyncEngine:
    """Return an engine on the test database.

    It keeps no connection, so each `asyncio.run` of a test can use it.
    """
    return create_async_engine(database_url, poolclass=NullPool)


@pytest.fixture
def log_debug_lines(caplog: pytest.LogCaptureFixture) -> None:
    """Keep every line of the package in `caplog`."""
    caplog.set_level(logging.DEBUG, logger="procrastinate_iteration")


@pytest.fixture
def alembic_config(migrated_database_url: URL) -> Iterator[Config]:
    """Yield the config of the Alembic project in `alembic_project`, on an empty database of its own."""
    project_database_name = f"{migrated_database_url.database}_alembic_project"
    database_identifier = sql.Identifier(project_database_name)
    drop_statement = sql.SQL("DROP DATABASE IF EXISTS {}").format(database_identifier)
    with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as connection:
        connection.execute(drop_statement)
        connection.execute(sql.SQL("CREATE DATABASE {}").format(database_identifier))

        yield make_alembic_config(migrated_database_url.set(database=project_database_name))

        connection.execute(drop_statement)
