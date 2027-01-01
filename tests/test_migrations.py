"""Tests of the package's revisions, beside Procrastinate's and a host app's own.

Docs: architecture/migrations.md#the-revisions
Docs: guides/apply-the-migrations-with-alembic.md
"""

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import URL, Connection, NullPool, create_engine, text

from database_schemas import read_applied_revisions, read_table_names
from procrastinate_iteration._internal.storage.tables import metadata


@pytest.fixture
def project_database_url(alembic_config: Config) -> URL:
    """Return the address of the database of the Alembic project."""
    return alembic_config.attributes["database_url"]


def read_index_and_constraint_definitions(connection: Connection) -> dict[str, str]:
    """Return PostgreSQL's own text of each index and constraint of the package's tables.

    The key of an index is its name, and the key of a constraint is its name after `constraint `.
    """
    # A primary key and its index have the same name, so the prefix keeps both in the dict.
    definitions_query = text(r"""
        SELECT indexname, indexdef FROM pg_indexes
        WHERE tablename LIKE 'procrastinate\_iteration\_%'
        UNION ALL
        SELECT 'constraint ' || conname, pg_get_constraintdef(pg_constraint.oid) FROM pg_constraint
        JOIN pg_class ON pg_class.oid = conrelid
        WHERE relname LIKE 'procrastinate\_iteration\_%'
    """)
    return {name: definition for name, definition in connection.execute(definitions_query)}


# ---- Main cases ----


@pytest.mark.main_case
def test_upgrade_applies_all_three_branches(alembic_config: Config, project_database_url: URL):
    command.upgrade(alembic_config, "heads")

    heads = set(ScriptDirectory.from_config(alembic_config).get_heads())
    assert len(heads) == 3
    assert {"app_0001", "procrastinate_iteration_0001"} < heads
    assert read_applied_revisions(project_database_url) == heads
    assert {"contacts", "procrastinate_jobs", *metadata.tables} <= read_table_names(project_database_url)


@pytest.mark.main_case
def test_autogenerate_drafts_nothing_for_tables_of_packages(alembic_config: Config):
    command.upgrade(alembic_config, "heads")

    # Raises when autogenerate would draft any change.
    command.check(alembic_config)


@pytest.mark.main_case
def test_downgrade_removes_only_tables_of_package(alembic_config: Config, project_database_url: URL):
    command.upgrade(alembic_config, "heads")
    table_names_before = read_table_names(project_database_url)
    applied_revisions_before = read_applied_revisions(project_database_url)

    command.downgrade(alembic_config, "procrastinate_iteration@base")

    assert read_table_names(project_database_url) == table_names_before - set(metadata.tables)
    assert read_applied_revisions(project_database_url) == applied_revisions_before - {"procrastinate_iteration_0001"}


@pytest.mark.main_case
def test_columns_of_revisions_equal_tables_of_code(database_url: URL):
    with create_engine(database_url, poolclass=NullPool).connect() as connection:
        migration_context = MigrationContext.configure(
            connection,
            opts={
                "include_name": lambda name, type_, parent_names: type_ != "table" or name in metadata.tables,
                "compare_type": True,
                "compare_server_default": True,
            },
        )
        differences = compare_metadata(migration_context, metadata)

    assert differences == []


@pytest.mark.main_case
def test_indexes_and_constraints_of_revisions_equal_tables_of_code(database_url: URL):
    # `compare_metadata` leaves out the condition of an index and the names of primary keys.
    with create_engine(database_url, poolclass=NullPool).connect() as connection:
        definitions_of_revisions = read_index_and_constraint_definitions(connection)
        # The end of the block rolls this back.
        metadata.drop_all(connection)
        metadata.create_all(connection)
        definitions_of_code = read_index_and_constraint_definitions(connection)

    assert "procrastinate_iteration_job_records_unfinished_tenant_idx" in definitions_of_revisions
    assert definitions_of_revisions == definitions_of_code
