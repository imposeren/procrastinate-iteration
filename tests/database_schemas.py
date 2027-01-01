"""The tables and the applied revisions that a test database holds."""

from alembic.migration import MigrationContext
from sqlalchemy import URL, NullPool, create_engine, inspect


def read_table_names(database_url: URL) -> set[str]:
    with create_engine(database_url, poolclass=NullPool).connect() as connection:
        return set(inspect(connection).get_table_names())


def read_applied_revisions(database_url: URL, *, version_table: str = "alembic_version") -> set[str]:
    """Return the revisions that a version table names, by default the one of the host app's Alembic."""
    with create_engine(database_url, poolclass=NullPool).connect() as connection:
        return set(MigrationContext.configure(connection, opts={"version_table": version_table}).get_current_heads())
