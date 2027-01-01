"""The Alembic environment of the migration command, which hands the open connection over.

No host app uses it.

Docs: architecture/migrations.md#the-migration-command
"""

from alembic import context

context.configure(
    connection=context.config.attributes["connection"],
    version_table=context.config.attributes["version_table"],
    transaction_per_migration=True,
)
with context.begin_transaction():
    context.run_migrations()
