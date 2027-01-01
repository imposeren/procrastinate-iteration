"""The Alembic environment of the test project, with the filter of the guide.

Docs: guides/apply-the-migrations-with-alembic.md
"""

from alembic import context
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, pool

target_metadata = MetaData()
Table("contacts", target_metadata, Column("id", Integer, primary_key=True))

engine = create_engine(context.config.attributes["database_url"], poolclass=pool.NullPool)


def include_name(name: str | None, type_: str, parent_names: object) -> bool:
    if type_ == "table" and name is not None:
        return not name.startswith("procrastinate_")
    return True


with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=target_metadata, include_name=include_name)
    with context.begin_transaction():
        context.run_migrations()
