"""Helpers for the tests of a host app's job definitions.

No code outside tests imports this module.

A host app is the app that uses this package, not a server.

A test of one job iteration needs only the job definition: it calls the method with a state and a `JobIterationContext`
that it makes itself, with a new `CallRecorder()`, and passes both states to `check_next_state`. A test of a whole
submitted job builds a job scheduler with `SettingsForTests` and `AlwaysGoUsageGuard`, submits, commits and calls
`run_submitted_job`.

Docs: architecture/jobs/testing.md
"""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar, Self, TypeVar
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import exists, select
from typing_extensions import override

from ._internal.job_definitions.model_classes import JobModelClasses
from ._internal.storage.job_records import LockedJobRecord, read_submitted_job
from ._internal.storage.state_fields import NewerRelease, check_all_unknown_fields_kept, check_unknown_fields_kept
from ._internal.storage.stored_models import ModelRefusalError, dump_model, hide_refused_values, restore_model
from ._internal.storage.tables import DATABASE_TIME, permits, waiting_entries
from .definitions import InputT, JobDefinition, StateModel, StateT
from .errors import JobSchedulerError, SavedStateFieldError, SetupError
from .scheduler import JobScheduler, get_entered_parts
from .settings import JobSchedulerSettings
from .submitted_jobs import SubmittedJob
from .usage_guard import Caller, CostEstimate, Go, NotNow, RecordedCall, Reserved, UsageItem

__all__ = [
    "AlwaysGoUsageGuard",
    "SettingsForTests",
    "StoredExampleError",
    "check_next_state",
    "check_stored_example",
    "run_submitted_job",
]

_ModelT = TypeVar("_ModelT", bound=BaseModel)


class SettingsForTests(JobSchedulerSettings):
    """Settings with which every job iteration is a checkpoint and a retry is due at once.

    It takes the same arguments as `JobSchedulerSettings` and makes the same checks.
    """

    job_checkpoint_iterations: int = Field(default=1, ge=1)
    """As in `JobSchedulerSettings`, with a checkpoint after every job iteration.

    So the state goes through its stored form after each one.
    """

    # Retries
    job_retry_first_delay_seconds: int = Field(default=0, ge=0)
    """As in `JobSchedulerSettings`, without a delay."""

    job_retry_max_delay_seconds: int = Field(default=0, ge=0)
    """As in `JobSchedulerSettings`, without a delay.

    Raise it together with `job_retry_first_delay_seconds`.
    """

    job_retry_max_jitter_seconds: int = Field(default=0, ge=0)
    """As in `JobSchedulerSettings`, without a jitter."""


class AlwaysGoUsageGuard:
    """A usage guard that always answers "go", says that every cost fits and charges nothing."""

    async def estimate(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> CostEstimate:
        """Answer that the cost fits, with an empty summary.

        Args:
            tenant: Not used.
            caller: Not used.
            items: Not used.
        """
        return CostEstimate(fits=True)

    async def check(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> Go | NotNow:
        """Answer "go".

        Args:
            tenant: Not used.
            caller: Not used.
            items: Not used.
        """
        return Go()

    async def reserve(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> Reserved[None] | NotNow:
        """Answer "go", with None as the reservation.

        Args:
            tenant: Not used.
            caller: Not used.
            items: Not used.
        """
        return Reserved(reservation=None)

    async def settle(self, reservation: None, calls: Sequence[RecordedCall] | None) -> float:
        """Charge nothing and return 0.

        Args:
            reservation: Not used.
            calls: Not used.
        """
        return 0

    async def report(self, tenant: str | None, caller: Caller, calls: Sequence[RecordedCall]) -> None:
        """Do nothing.

        Args:
            tenant: Not used.
            caller: Not used.
            calls: Not used.
        """


async def run_submitted_job(job_scheduler: JobScheduler, job_id: UUID) -> SubmittedJob:
    """Run a submitted job in this process until it ends or nothing of it is due.

    It starts no worker. A test that waits for a later time, such as after a "not now", calls it again then. An error
    that the package's own work raises, such as one of the database, reaches the test as it is.

    An error of a dispatch, such as one of the usage guard's `check`, is logged only. When the submitted job is still
    due then, its dispatch is tried again, three times in all.

    Commit the submit first. A test inside an outer transaction builds the job scheduler on its open
    `AsyncConnection`, makes its own sessions on the same connection with
    `join_transaction_mode="create_savepoint"`, and commits or closes its session before this call.

    Args:
        job_scheduler: An entered job scheduler, built on an engine or on a connection.
        job_id: The submitted job's ID, from `SubmitAccepted`.

    Returns:
        The submitted job, as `JobScheduler.read` gives it afterwards.

    Raises:
        JobSchedulerError: The submitted job is due and could not be dispatched.
        LookupError: No job record has the ID, such as when the test did not commit its submit.
        SetupError: The job scheduler is not entered or was left, or the job definition of an unfinished submitted job
            is not registered in it.
    """
    return await _SubmittedJobRun(job_scheduler, job_id).run()


class _SubmittedJobRun:
    """One call of the test runner: a submitted job, run without a worker with the parts of a job scheduler."""

    MAX_DISPATCHER_RUNS: ClassVar[int] = 3
    """How often the test runner tries to dispatch a submitted job that stays due."""

    def __init__(self, job_scheduler: JobScheduler, job_id: UUID) -> None:
        """Take the parts of the job scheduler.

        Raise when it is not entered.
        """
        self.scheduler_parts = get_entered_parts(job_scheduler)
        self.job_id = job_id

    async def run(self) -> SubmittedJob:
        """Run the submitted job until it ends or nothing of it is due, and return it as it is then."""
        submitted_job = await self.read_submitted_job()
        if (
            submitted_job.ending is None
            and self.scheduler_parts.registry.find_by_name(submitted_job.job_definition_name) is None
        ):
            # The loop leaves such a submitted job alone, so the runs below would never end.
            raise SetupError(
                "The job definition of the submitted job is not registered",
                details=f"`{submitted_job.job_definition_name}`",
            )
        while submitted_job.ending is None:
            procrastinate_job_id = await self.ensure_dispatch(submitted_job.tenant)
            if procrastinate_job_id is None:
                return await self.read_submitted_job()
            await self.scheduler_parts.job_runner.run(
                self.job_id, procrastinate_job_id=procrastinate_job_id, should_stop=self.should_stop_run
            )
            # No worker runs here, so finish the Procrastinate job as one would. It has succeeded even when the
            # submitted job failed, whose ending is in the job record.
            async with self.scheduler_parts.job_database.begin_transaction() as session:
                await self.scheduler_parts.job_writer.finish_job_as_succeeded(session, procrastinate_job_id)
            submitted_job = await self.read_submitted_job()
        return submitted_job

    async def read_submitted_job(self) -> SubmittedJob:
        """Read a submitted job as it is now.

        Raise when there is none.
        """
        async with self.scheduler_parts.job_database.begin_transaction() as session:
            submitted_job = await read_submitted_job(session, self.job_id)
        if submitted_job is None:
            raise LookupError("No job record has this ID. Commit the submit before the submitted job runs", self.job_id)
        return submitted_job

    async def ensure_dispatch(self, tenant: str) -> int | None:
        """Return the Procrastinate job that holds the submitted job's permit, after a dispatch when it has none yet.

        None means that the submitted job waits for a later time. Raise when it is due and no run of the dispatcher took
        it.
        """
        # One statement, since the job scheduler's own dispatch after a commit may still go on
        dispatch_query = select(
            select(permits.c.procrastinate_job_id).where(permits.c.job_id == self.job_id).scalar_subquery(),
            exists().where(waiting_entries.c.job_id == self.job_id, waiting_entries.c.due_at <= DATABASE_TIME),
        )
        for finished_dispatcher_runs_count in range(self.MAX_DISPATCHER_RUNS + 1):
            async with self.scheduler_parts.job_database.begin_transaction() as session:
                # Waits for another run of the dispatcher that has the submitted job, since the one below leaves it out
                # then
                await LockedJobRecord.lock(session, self.job_id)
                procrastinate_job_id, is_due = (await session.execute(dispatch_query)).one()
            if procrastinate_job_id is not None or not is_due:
                return procrastinate_job_id
            if finished_dispatcher_runs_count < self.MAX_DISPATCHER_RUNS:
                await self.scheduler_parts.dispatcher.run(tenant)
        raise JobSchedulerError("The submitted job is due and could not be dispatched. The log has the error")

    @staticmethod
    def should_stop_run() -> bool:
        """Return whether a worker is told to stop.

        There is no worker, so the answer is always no.
        """
        return False


class StoredExampleError(JobSchedulerError):
    """The current models do not read a stored example of an earlier release, or lose a part of it."""

    path: Path
    """See `__init__`."""

    details: str | None
    """See `__init__`."""

    def __init__(self, message: str, *, path: Path, details: str | None = None) -> None:
        """Make the error, whose text holds the message, the file and the details, and no value of the example.

        Args:
            message: What is wrong.
            path: The file of the example.
            details: What of the example is meant, such as a model with the kinds of its problems, the two versions
                or a field. None when the message says everything.
        """
        super().__init__(message)
        self.path = path
        self.details = details

    @override
    def __str__(self) -> str:
        """Return the message with the file, and with the details when there are any."""
        details = "" if self.details is None else f", {self.details}"
        return f"{super().__str__()} (file: {self.path}{details})"

    @classmethod
    def _make_invalid_json_error(cls, path: Path) -> Self:
        """Make the error for a file that holds something else than JSON."""
        return cls("The file of a stored example holds no JSON", path=path)

    @classmethod
    def _make_refused_example_error(cls, error: ModelRefusalError, path: Path) -> Self:
        """Make the error for an example that its model refuses, with the kinds of the problems and without a value."""
        return cls(
            "The current model refuses a stored example",
            path=path,
            details=f"model: `{error.model_name}`, problems: {', '.join(error.problems)}",
        )


def check_stored_example(
    definition: JobDefinition[InputT, StateT],
    *,
    input_path: Path,
    state_path: Path,
    state_version: int,
) -> StateT:
    """Check that the current models read an earlier release's input and state.

    Keep one example of each for every release whose submitted jobs may still be unfinished. Write the files with
    `model_dump_json()` when a release changes the input or the saved state, and never change them afterwards.

    Args:
        definition: The job definition with the current models.
        input_path: The JSON file of the input.
        state_path: The JSON file of the saved state.
        state_version: The `JobDefinition.state_version` that the example's release had.

    Returns:
        The state that was read, with an unknown field that the helper added to each model in it. A test runs a job
        iteration on it and passes both states to `check_next_state`, to see that the unknown fields are kept.

    Raises:
        StoredExampleError: One of these cases, which the text names together with the file:

            - A file cannot be read, such as a missing one, or holds no JSON.
            - The current model refuses the input or the saved state, or cannot save the state again.
            - `state_version` is not the current one.
            - An unknown field is gone after a save.
    """
    input_model, state_model = JobModelClasses.get_model_classes(type(definition))
    _read_example(input_model, input_path)
    # Before the state, which another version may well refuse
    if state_version != definition.state_version:
        raise StoredExampleError(
            "The stored state has another schema version than the job definition",
            path=state_path,
            details=f"version: {state_version}, current version: {definition.state_version}",
        )
    stored_state: StateT = _read_example(state_model, state_path)
    try:
        state = NewerRelease.add_unknown_fields(stored_state)
        with hide_refused_values():
            saved_state: StateT = restore_model(state_model, dump_model(state))
        check_all_unknown_fields_kept(state, saved_state)
    except ModelRefusalError as error:
        raise StoredExampleError._make_refused_example_error(error, state_path) from None
    except SavedStateFieldError as error:
        raise StoredExampleError(
            "An unknown field of the stored state is gone after a save",
            path=state_path,
            details=f"field: `{error.field_path}`",
        ) from None
    return saved_state


def _read_example(model_class: type[_ModelT], path: Path) -> _ModelT:
    """Read a stored example with its current model, as the loop reads an input or a state."""
    try:
        example_text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise StoredExampleError(
            "The file of a stored example cannot be read", path=path, details=f"error class: {type(error).__name__}"
        ) from error
    except UnicodeDecodeError:
        # Without the error, whose text holds a part of the file
        raise StoredExampleError._make_invalid_json_error(path) from None
    try:
        stored_values = json.loads(example_text)
    except json.JSONDecodeError:
        raise StoredExampleError._make_invalid_json_error(path) from None
    try:
        with hide_refused_values():
            return restore_model(model_class, stored_values)
    except ModelRefusalError as error:
        raise StoredExampleError._make_refused_example_error(error, path) from None


def check_next_state(state_before: StateModel, state_after: StateModel) -> None:
    """Check that a job iteration kept the unknown fields of its state, as the package does after each one.

    It compares the names of the unknown fields of the two states, and of each model that a field holds directly, at any
    depth, where both states hold a model of the same class. It does not compare models inside a list or a dict.

    Args:
        state_before: The state that the job iteration got.
        state_after: The state in the job iteration's result.

    Raises:
        SavedStateFieldError: The unknown fields differ, such as after a misspelled field name or a state built anew.
    """
    check_unknown_fields_kept(state_before, state_after)
