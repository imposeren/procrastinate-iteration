"""The migration command, which applies the package's revisions for a host app without Alembic.

Nothing that it prints holds the database address, not even the text of an error that could show a part of it.

Docs: architecture/migrations.md#the-migration-command
Docs: architecture/migrations.md#concurrency-and-failure
Docs: guides/apply-the-migrations-without-alembic.md
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from time import monotonic, sleep
from typing import NoReturn

import psycopg
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, NullPool, create_engine, func, select
from sqlalchemy.exc import DBAPIError
from typing_extensions import override

from procrastinate_iteration._internal.address_errors import describe_address_error
from procrastinate_iteration._internal.base_errors import DetailedError

VERSION_TABLE_NAME = "procrastinate_iteration_alembic_version"

ENVIRONMENT_FOLDER = Path(__file__).parent / "environment"
"""The folder from which Alembic reads the environment."""

REVISIONS_FOLDER = Path(__file__).parents[2] / "migrations" / "versions"
"""The folder from which Alembic reads the revisions."""

LOCK_NAME = "procrastinate_iteration.migrate"
"""The name of the lock that lets one run after the other work on a database.

The name is the same in every release.
"""

LOCK_POLL_INTERVAL_S = 0.5
LOCK_WAIT_TIMEOUT_S = 600


class MigrationError(DetailedError):
    """The command failed.

    The error's text is for the person who ran the command, and holds nothing of the database address.
    """


class ArgumentParser(argparse.ArgumentParser):
    """A parser whose errors do not repeat the arguments, since each of them may be a part of the address."""

    @override
    def error(self, message: str) -> NoReturn:
        """Print the usage and what the command takes, and exit with the status 2.

        Args:
            message: Not used. It can hold an argument.
        """
        super().error("the command is `migrate`, with the database address as its one argument, in quotes")


def run_command_line(arguments: Sequence[str]) -> int:
    """Run the command that the arguments name, and print what it did.

    Args:
        arguments: The arguments after the name of the program.

    Returns:
        The exit status: 0 when every revision is applied or a newer release has migrated the database, and 1 after an
        error, which stands on stderr.

    Raises:
        SystemExit: The arguments are wrong (status 2), or they ask for the help (status 0).
    """
    parser = ArgumentParser(prog="python -m procrastinate_iteration")
    migrate_parser = parser.add_subparsers(required=True, metavar="migrate").add_parser(
        "migrate", description="Create or update the tables of procrastinate-iteration, for a host app without Alembic."
    )
    migrate_parser.add_argument(
        "address",
        help="the database, as a libpq URI or connection string, such as postgresql://user@host:5432/name. libpq's"
        " environment variables, such as PGPASSWORD, give what it leaves out",
    )
    try:
        # Closing the connection also gives the lock back.
        with connect(parser.parse_args(arguments).address) as connection:
            MigrationRun(connection).apply_missing_revisions()
    except MigrationError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def connect(address: str) -> Connection:
    """Connect to the database.

    The caller closes the connection.
    """
    engine = create_engine("postgresql+psycopg://", creator=lambda: psycopg.connect(address), poolclass=NullPool)
    try:
        return engine.connect()
    except Exception as error:  # noqa: BLE001 - whatever it is, its text could show the address
        raise MigrationError(
            "The database cannot be reached with this address", details=f"error class: {type(error).__name__}"
        ) from None


class MigrationRun:
    """One run of the command on a connection of its own."""

    def __init__(self, connection: Connection) -> None:
        """Take the connection, which keeps the lock of the run until the caller closes it."""
        self.connection = connection

    def apply_missing_revisions(self) -> None:
        """Apply the revisions that the database lacks, and print a line for each once it is committed.

        A database with a revision of a newer release, as after a rollback of the host app, is left as it is.
        """
        try:
            self.wait_for_lock()
            config = self.make_alembic_config()
            script_directory = ScriptDirectory.from_config(config)
            applied_heads = self.read_applied_heads()
            newer_heads = applied_heads - {script.revision for script in script_directory.walk_revisions()}
            # In the order in which they are applied. Alembic knows no way from a revision of a newer release.
            missing_scripts = (
                ()
                if newer_heads
                else tuple(script_directory.iterate_revisions("head", tuple(applied_heads) or None))[::-1]
            )
        except MigrationError:
            raise
        except Exception as error:  # noqa: BLE001 - described without the address
            raise MigrationError(
                "The migration could not start", details=f"error: {self.describe_error(error)}"
            ) from None
        if newer_heads:
            print(
                f"Nothing is applied, since the database holds a revision of a newer release: {', '.join(newer_heads)}"
            )
            return
        if not missing_scripts:
            print("There is no revision to apply")
        for script in missing_scripts:
            try:
                command.upgrade(config, script.revision)
            except Exception as error:  # noqa: BLE001 - described without the address
                raise MigrationError(
                    "A revision failed, and the ones before it stay applied",
                    details=f"revision: {script.revision}, error: {self.describe_error(error)}",
                ) from None
            title = script.longdoc.partition("\n")[0]
            print(f"Applied {script.revision}: {title}", flush=True)

    def wait_for_lock(self) -> None:
        """Take the lock of the command, which the connection keeps until it is closed.

        Raise after the timeout.
        """
        lock_query = select(func.pg_try_advisory_lock(func.hashtextextended(LOCK_NAME, 0)))
        deadline_s = monotonic() + LOCK_WAIT_TIMEOUT_S
        # It asks again and again and does not wait in the database: a concurrent index build of the run that has the
        # lock waits for every open statement, so the two would block each other.
        while True:
            has_lock = self.connection.scalar(lock_query)
            self.connection.commit()
            if has_lock:
                return
            if monotonic() >= deadline_s:
                raise MigrationError(
                    "Another run of this command has not ended in time",
                    details=f"timeout in seconds: {LOCK_WAIT_TIMEOUT_S}",
                )
            sleep(LOCK_POLL_INTERVAL_S)

    def make_alembic_config(self) -> Config:
        """Make the configuration that a host app has in its `alembic.ini`."""
        config = Config(attributes={"connection": self.connection, "version_table": VERSION_TABLE_NAME})
        config.set_main_option("path_separator", "newline")
        # Alembic takes a percent sign as the start of a placeholder.
        config.set_main_option("script_location", str(ENVIRONMENT_FOLDER).replace("%", "%%"))
        config.set_main_option("version_locations", str(REVISIONS_FOLDER).replace("%", "%%"))
        return config

    def read_applied_heads(self) -> set[str]:
        """Return the revisions that the version table names, which are none before the first run."""
        applied_heads = set(
            MigrationContext.configure(self.connection, opts={"version_table": VERSION_TABLE_NAME}).get_current_heads()
        )
        # Alembic begins a transaction per revision only on a connection without an open one.
        self.connection.rollback()
        return applied_heads

    @staticmethod
    def describe_error(error: Exception) -> str:
        """Return the database's own message, or only the classes of the error when its text could show the address."""
        if isinstance(error, DBAPIError) and isinstance(error.orig, psycopg.Error):
            database_message = error.orig.diag.message_primary
            if database_message is not None:
                return f"{type(error.orig).__name__}: {database_message}"
        error_class_names = describe_address_error(error)
        if error_class_names is not None:
            return error_class_names
        return f"{type(error).__name__}: {error}"
