"""Tests of the migration command, run as a host app runs it, and of a later move to Alembic.

Docs: architecture/migrations.md#the-migration-command
Docs: architecture/migrations.md#concurrency-and-failure
Docs: guides/apply-the-migrations-without-alembic.md
Docs: guides/apply-the-migrations-with-alembic.md#if-something-goes-wrong
"""

import shutil
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from procrastinate.schema import SchemaManager
from sqlalchemy import URL

from database_schemas import read_applied_revisions, read_table_names
from procrastinate_iteration._internal.migrate import migrate
from procrastinate_iteration._internal.storage.tables import metadata
from times import POLL_INTERVAL_S

MIGRATE_LOCK_QUERY = "SELECT pg_advisory_lock(hashtextextended('procrastinate_iteration.migrate', 0))"

PROCESS_TIMEOUT_S = 60
"""Only ends a test that would hang."""

REVISION_TEMPLATE = '''"""{title}

More about it.
"""

from alembic import op

revision = "procrastinate_iteration_{number}"
down_revision = "procrastinate_iteration_{number_before}"


def upgrade():
    op.execute("CREATE TABLE {table_name} (id bigint)")
    {last_line}
'''

VERSION_TABLE_NAME = "procrastinate_iteration_alembic_version"

# Output lines of the command
APPLIED_FIRST_REVISION_LINE = (
    "Applied procrastinate_iteration_0001: Create the job records, the waiting list, the permits and the wake-ups.\n"
)
NOTHING_TO_APPLY_LINE = "There is no revision to apply\n"


@pytest.fixture
def empty_database_url(alembic_config: Config) -> URL:
    """Return the address of a database of its own without any table, for SQLAlchemy."""
    return alembic_config.attributes["database_url"]


@pytest.fixture
def empty_database_address(empty_database_url: URL) -> str:
    """Return the address of a database of its own without any table, as a host app passes it in."""
    return empty_database_url.set(drivername="postgresql").render_as_string(hide_password=False)


def run_command(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "procrastinate_iteration", *arguments],
        capture_output=True,
        text=True,
        timeout=PROCESS_TIMEOUT_S,
        check=False,
    )


def use_copied_revisions(parent_folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Copy the package's revisions into a new folder below the given one, and let the command read them there."""
    # A percent sign and a space in the path of the installed package mean nothing to Alembic.
    revisions_folder = parent_folder / "100% of revisions"
    shutil.copytree(migrate.REVISIONS_FOLDER, revisions_folder, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(migrate, "REVISIONS_FOLDER", revisions_folder)
    return revisions_folder


def write_revision(revisions_folder: Path, *, number: str, number_before: str, title: str, last_line: str) -> None:
    """Write a revision that makes the table `table_<number>` and runs a line of Python after that."""
    (revisions_folder / f"procrastinate_iteration_{number}.py").write_text(
        REVISION_TEMPLATE.format(
            number=number,
            number_before=number_before,
            title=title,
            table_name=f"table_{number}",
            last_line=last_line,
        )
    )


# ---- Main cases ----


@pytest.mark.main_case
def test_first_run_applies_revisions_and_second_run_nothing(empty_database_address: str, empty_database_url: URL):
    first_run = run_command("migrate", empty_database_address)
    table_names = read_table_names(empty_database_url)
    second_run = run_command("migrate", empty_database_address)

    assert (first_run.returncode, first_run.stdout, first_run.stderr) == (0, APPLIED_FIRST_REVISION_LINE, "")
    assert table_names == {*metadata.tables, VERSION_TABLE_NAME}
    assert (second_run.returncode, second_run.stdout, second_run.stderr) == (0, NOTHING_TO_APPLY_LINE, "")


@pytest.mark.main_case
def test_failed_revision_keeps_earlier_ones_and_next_run_goes_on(
    empty_database_address: str,
    empty_database_url: URL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    revisions_folder = use_copied_revisions(tmp_path, monkeypatch)
    write_revision(
        revisions_folder,
        number="0002",
        number_before="0001",
        title="Add a table.",
        last_line='op.execute("SELECT 1")',
    )
    write_revision(
        revisions_folder,
        number="0003",
        number_before="0002",
        title="Add one more table.",
        last_line='op.execute("SELECT * FROM missing_table")',
    )

    failed_status = migrate.run_command_line(["migrate", empty_database_address])
    failed_output = capsys.readouterr()
    table_names_after_failure = read_table_names(empty_database_url)
    revisions_after_failure = read_applied_revisions(empty_database_url, version_table=VERSION_TABLE_NAME)
    with psycopg.connect(empty_database_address) as connection:
        connection.execute("CREATE TABLE missing_table (id bigint)")
    status = migrate.run_command_line(["migrate", empty_database_address])
    output = capsys.readouterr()

    assert failed_status == 1
    assert failed_output.out == APPLIED_FIRST_REVISION_LINE + "Applied procrastinate_iteration_0002: Add a table.\n"
    assert failed_output.err == (
        "A revision failed, and the ones before it stay applied (revision: procrastinate_iteration_0003,"
        ' error: UndefinedTable: relation "missing_table" does not exist)\n'
    )
    assert "table_0002" in table_names_after_failure
    assert "table_0003" not in table_names_after_failure
    assert revisions_after_failure == {"procrastinate_iteration_0002"}
    assert (status, output.out, output.err) == (0, "Applied procrastinate_iteration_0003: Add one more table.\n", "")
    assert read_applied_revisions(empty_database_url, version_table=VERSION_TABLE_NAME) == {
        "procrastinate_iteration_0003"
    }


@pytest.mark.main_case
def test_lost_connection_is_error_without_its_text(
    empty_database_address: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    write_revision(
        use_copied_revisions(tmp_path, monkeypatch),
        number="0002",
        number_before="0001",
        title="Lose the connection.",
        last_line='op.get_bind().connection.driver_connection.close(); op.execute("SELECT 1")',
    )

    status = migrate.run_command_line(["migrate", empty_database_address])

    assert status == 1
    assert capsys.readouterr().err == (
        "A revision failed, and the ones before it stay applied (revision: procrastinate_iteration_0002, error:"
        " OperationalError, OperationalError)\n"
    )


@pytest.mark.main_case
def test_database_with_revision_of_newer_release_is_left_alone(empty_database_address: str, empty_database_url: URL):
    run_command("migrate", empty_database_address)
    with psycopg.connect(empty_database_address) as connection:
        connection.execute(
            "UPDATE procrastinate_iteration_alembic_version SET version_num = 'procrastinate_iteration_9999'"
        )

    run = run_command("migrate", empty_database_address)

    assert (run.returncode, run.stderr) == (0, "")
    assert run.stdout == (
        "Nothing is applied, since the database holds a revision of a newer release: procrastinate_iteration_9999\n"
    )
    assert read_applied_revisions(empty_database_url, version_table=VERSION_TABLE_NAME) == {
        "procrastinate_iteration_9999"
    }


@pytest.mark.main_case
@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(["migrate"], id="no-address"),
        pytest.param(["postgresql://secret-user@127.0.0.1/secret"], id="no-command"),
        pytest.param(["migrate", "host=127.0.0.1", "password=secret"], id="address-without-quotes"),
    ],
)
def test_wrong_arguments_are_error_that_repeats_none_of_them(arguments: list[str]):
    run = run_command(*arguments)

    assert (run.returncode, run.stdout) == (2, "")
    assert run.stderr.endswith(
        "error: the command is `migrate`, with the database address as its one argument, in quotes\n"
    )
    assert "secret" not in run.stderr
    assert "127.0.0.1" not in run.stderr


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("address", "error_class_name"),
    [
        # Nothing listens on this port.
        pytest.param("postgresql://secret-user:secret@127.0.0.1:1/secret", "OperationalError", id="unreachable"),
        pytest.param("postgresql://secret-user:secret@[127.0.0.1/secret", "ProgrammingError", id="unreadable"),
    ],
)
def test_database_that_cannot_be_reached_is_error_without_address(address: str, error_class_name: str):
    run = run_command("migrate", address)

    assert (run.returncode, run.stdout) == (1, "")
    assert run.stderr == (f"The database cannot be reached with this address (error class: {error_class_name})\n")


@pytest.mark.main_case
def test_two_runs_at_same_time_apply_each_revision_once(empty_database_address: str):
    arguments = [sys.executable, "-m", "procrastinate_iteration", "migrate", empty_database_address]
    with psycopg.connect(empty_database_address, autocommit=True) as connection:
        # Both runs have come to the lock before either of them gets it.
        connection.execute(MIGRATE_LOCK_QUERY)
        runs: list[subprocess.Popen[str]] = []
        outputs: list[tuple[str, str]] = []
        try:
            for _ in range(2):
                runs.append(subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            # A run that waits asks for the lock and commits, again and again, and makes no other commit before that.
            waiting_runs_query = (
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                " AND pid <> pg_backend_pid() AND (query = 'COMMIT' OR query LIKE '%pg_try_advisory_lock%')"
            )
            deadline_s = monotonic() + PROCESS_TIMEOUT_S
            while connection.execute(waiting_runs_query).fetchone() != (2,):
                assert all(run.poll() is None for run in runs)
                assert monotonic() < deadline_s
                sleep(POLL_INTERVAL_S)
            connection.execute("SELECT pg_advisory_unlock_all()")
            for run in runs:
                outputs.append(run.communicate(timeout=PROCESS_TIMEOUT_S))
        finally:
            for run in runs:
                run.kill()
                run.wait()

    assert [run.returncode for run in runs] == [0, 0]
    assert sorted(outputs) == [(APPLIED_FIRST_REVISION_LINE, ""), (NOTHING_TO_APPLY_LINE, "")]


@pytest.mark.main_case
def test_host_app_moves_to_alembic_with_two_stamps(
    empty_database_address: str, empty_database_url: URL, alembic_config: Config
):
    with psycopg.connect(empty_database_address) as connection:
        connection.execute(SchemaManager.get_schema())
    run_command("migrate", empty_database_address)
    table_names_before = read_table_names(empty_database_url)

    command.stamp(alembic_config, "procrastinate@head")
    command.stamp(alembic_config, "procrastinate_iteration@head")
    # Would fail if it made one of the tables again
    command.upgrade(alembic_config, "heads")

    # The host app's own table and Alembic's
    assert read_table_names(empty_database_url) == table_names_before | {"contacts", "alembic_version"}
    # Raises when a branch is not at its head.
    command.current(alembic_config, check_heads=True)


# ---- Side cases ----


@pytest.mark.side_case
def test_error_of_revision_outside_database_is_shown_with_its_text(
    empty_database_address: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    write_revision(
        use_copied_revisions(tmp_path, monkeypatch),
        number="0002",
        number_before="0001",
        title="Run into a bug.",
        last_line='raise RuntimeError("the revision has a bug")',
    )

    status = migrate.run_command_line(["migrate", empty_database_address])

    assert status == 1
    assert capsys.readouterr().err == (
        "A revision failed, and the ones before it stay applied (revision: procrastinate_iteration_0002, error:"
        " RuntimeError: the revision has a bug)\n"
    )


@pytest.mark.side_case
def test_run_ends_when_other_run_keeps_lock_for_too_long(
    empty_database_address: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(migrate, "LOCK_WAIT_TIMEOUT_S", 0)

    with psycopg.connect(empty_database_address) as connection:
        connection.execute(MIGRATE_LOCK_QUERY)
        status = migrate.run_command_line(["migrate", empty_database_address])

    assert status == 1
    assert capsys.readouterr().err == ("Another run of this command has not ended in time (timeout in seconds: 0)\n")


# ---- Rare cases ----


# Only a version table that was changed by hand looks like this. The test stays, since the command then has to say
# what is wrong.
@pytest.mark.rare_case
def test_version_table_without_its_column_keeps_migration_from_starting(empty_database_address: str):
    with psycopg.connect(empty_database_address) as connection:
        connection.execute("CREATE TABLE procrastinate_iteration_alembic_version (id bigint)")

    run = run_command("migrate", empty_database_address)

    assert (run.returncode, run.stdout) == (1, "")
    assert run.stderr == (
        "The migration could not start (error: UndefinedColumn: column"
        " procrastinate_iteration_alembic_version.version_num does not exist)\n"
    )
