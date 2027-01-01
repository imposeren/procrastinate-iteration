"""Tests of the test helpers: the runner, in both ways in which a host app keeps its tests apart, and stored examples.

Docs: architecture/jobs/testing.md#the-test-runner
Docs: architecture/jobs/testing.md#stored-examples-of-earlier-releases
Docs: architecture/jobs/releases.md#changing-a-saved-state
Docs: architecture/jobs/releases.md#a-job-definitions-input-across-releases
Docs: architecture/setup.md#the-dispatch-after-a-callers-commit
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from procrastinate import PsycopgConnector
from pydantic import AliasChoices, AliasPath, Field, model_serializer
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from crm_jobs import (
    CheckingUsageGuard,
    ImportContacts,
    ImportDeals,
    ImportInput,
    ImportState,
    ImportWithSteps,
    finish,
    go_on,
    make_failing_step,
)
from database_rows import (
    LARGEST_BIGINT,
    insert_job_record,
    insert_waiting_job,
    read_procrastinate_jobs,
    read_rows_of,
    wait_for_waiting_lock,
)
from job_runs import make_job_scheduler, submit_import
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME, job_records, permits, waiting_entries
from procrastinate_iteration.definitions import (
    Finish,
    InputModel,
    IterationResult,
    JobDefinition,
    JobIterationContext,
    ResourceUses,
    StateModel,
    StateT,
    job_iteration,
)
from procrastinate_iteration.errors import (
    CallOutcome,
    JobSchedulerError,
    SavedStateFieldError,
    SetupError,
    TemporaryError,
)
from procrastinate_iteration.scheduler import JobScheduler
from procrastinate_iteration.submitted_jobs import (
    EndCause,
    JobEnding,
    JobStatus,
    LastError,
    LastErrorKind,
    LimitName,
    PendingReason,
    SubmitAccepted,
)
from procrastinate_iteration.testing import (
    StoredExampleError,
    check_next_state,
    check_stored_example,
    run_submitted_job,
)
from procrastinate_iteration.usage_guard import CallRecorder, Go, NotNow

MAX_DISPATCH_TRIES = 3
"""How often the test runner tries to dispatch a submitted job that stays due."""

RUN_SUBMITTED_JOB_TASK_NAME = "procrastinate_iteration.run_submitted_job"


class Cursor(StateModel):
    token: str = ""


class SyncState(StateModel):
    """A state with models in each place, and with names that the added unknown field may not have."""

    cursor: Cursor = Cursor()
    pages: list[Cursor] = Field(default_factory=list)
    cursor_by_list: dict[str, Cursor] = Field(default_factory=dict)
    field_of_newer_release: int = 0
    renamed_field_value: int = Field(
        default=0,
        validation_alias=AliasChoices("field_of_newer_release_", AliasPath("field_of_newer_release__", 0)),
        serialization_alias="field_of_newer_release_",
    )
    # Not saved, so nothing but the name under which each is read tells of it
    text_alias_value: int = Field(default=0, validation_alias="field_of_newer_release___", exclude=True)
    path_alias_value: int = Field(default=0, validation_alias=AliasPath("field_of_newer_release____", 0), exclude=True)


class SyncInput(InputModel):
    list_id: str


class SyncDefinition(JobDefinition[SyncInput, StateT]):
    """What the job definitions of the stored examples share.

    No test submits one.
    """

    state_version = 3

    def get_target(self, job_input: SyncInput) -> str:
        return job_input.list_id

    def get_resources(self, tenant: str, job_input: SyncInput) -> ResourceUses:
        return ResourceUses()

    def make_first_state(self, job_input: SyncInput) -> StateT:
        raise NotImplementedError


class SyncContacts(SyncDefinition[SyncState]):
    @job_iteration(idempotent=True)
    async def copy_cursor(
        self, state: SyncState, context: JobIterationContext[SyncInput]
    ) -> IterationResult[SyncState]:
        return Finish(state.model_copy(update={"cursor": state.cursor.model_copy(update={"token": "next"})}))

    @job_iteration(idempotent=True)
    async def build_cursor_anew(
        self, state: SyncState, context: JobIterationContext[SyncInput]
    ) -> IterationResult[SyncState]:
        return Finish(state.model_copy(update={"cursor": Cursor(token="next")}))


class LosingCursor(StateModel):
    """A model that saves only the field that it knows."""

    token: str = ""

    @model_serializer
    def serialize_token_only(self) -> dict[str, str]:
        return {"token": self.token}


class DroppingCursor(StateModel, extra="ignore"):
    token: str = ""


class LosingState(StateModel):
    pages: list[LosingCursor]


class DroppingState(StateModel):
    pages: list[DroppingCursor]


class RenamingState(StateModel):
    """A model that reads its field under another name than the one under which it saves it."""

    next_page: int = Field(validation_alias="nextPage")


@dataclass
class PageRange:
    first_page: int = 1


class StateWithDataclass(StateModel):
    page_range: PageRange


class SyncWithDataclassInState(SyncDefinition[StateWithDataclass]):
    """A job definition whose state holds a class that is no model, which `JobScheduler.register` refuses too."""


class SyncWithRenamingState(SyncDefinition[RenamingState]):
    pass


class SyncWithLosingState(SyncDefinition[LosingState]):
    pass


class SyncWithDroppingState(SyncDefinition[DroppingState]):
    """A job definition whose state drops unknown fields.

    `JobScheduler.register` refuses it, and an author may run the check before that.
    """


def write_example_files(
    folder: Path, *, input_text: str = '{"list_id": "customers"}', state_text: str = "{}"
) -> dict[str, Any]:
    """Write the two files of an example, and return the arguments that name them."""
    input_path = folder / "input.json"
    input_path.write_text(input_text)
    state_path = folder / "state.json"
    state_path.write_text(state_text)
    return {"input_path": input_path, "state_path": state_path}


async def submit_and_commit(
    job_scheduler: JobScheduler,
    bind: AsyncEngine | AsyncConnection,
    definition_class: type[JobDefinition[ImportInput, ImportState]] = ImportContacts,
    *,
    page_count: int = 1,
) -> UUID:
    """Submit an import with a session of the test, as a host app does, and return its ID."""
    async with (
        AsyncSession(bind, join_transaction_mode="create_savepoint") as session,
        session.begin(),
    ):
        answer = await submit_import(
            job_scheduler,
            definition_class=definition_class,
            job_input=ImportInput(page_count=page_count),
            session=session,
        )
    assert isinstance(answer, SubmitAccepted)
    return answer.job_id


# ---- Main cases ----


@pytest.mark.main_case
def test_submitted_job_runs_to_its_end_on_engine(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch):
    open_procrastinate_pool = AsyncMock()
    monkeypatch.setattr(PsycopgConnector, "open_async", open_procrastinate_pool)

    async def submit_and_run():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            # The job scheduler's own dispatch after this commit may still go on during the run.
            job_id = await submit_and_commit(job_scheduler, engine, page_count=3)
            submitted_job = await run_submitted_job(job_scheduler, job_id)
        return (
            job_id,
            submitted_job,
            await read_rows_of(engine, job_records),
            await read_rows_of(engine, permits),
            await read_procrastinate_jobs(engine),
        )

    job_id, submitted_job, [record], permit_rows, [procrastinate_job] = asyncio.run(submit_and_run())

    assert (submitted_job.id, submitted_job.status) == (job_id, JobStatus.SUCCEEDED)
    assert submitted_job.ending is not None
    assert submitted_job.ending.cause is EndCause.FINISHED
    assert submitted_job.progress_summary.finished_iterations_count == 3
    assert (record["status"], record["saved_state"]) == ("succeeded", {"next_page": 4})
    assert permit_rows == []
    assert (procrastinate_job["task_name"], procrastinate_job["status"]) == (RUN_SUBMITTED_JOB_TASK_NAME, "succeeded")
    open_procrastinate_pool.assert_not_called()


@pytest.mark.main_case
def test_submitted_job_runs_to_its_end_in_outer_transaction_that_is_rolled_back(engine: AsyncEngine):
    async def submit_run_and_roll_back():
        async with engine.connect() as connection:
            outer_transaction = await connection.begin()
            async with make_job_scheduler(connection, ImportContacts()) as job_scheduler:
                job_id = await submit_and_commit(job_scheduler, connection, page_count=3)
                submitted_job = await run_submitted_job(job_scheduler, job_id)
            saved_state = await connection.scalar(select(job_records.c.saved_state))
            await outer_transaction.rollback()
        return (
            submitted_job,
            saved_state,
            await read_rows_of(engine, job_records),
            await read_procrastinate_jobs(engine),
        )

    submitted_job, saved_state, records_after_rollback, procrastinate_jobs_after_rollback = asyncio.run(
        submit_run_and_roll_back()
    )

    assert submitted_job.status is JobStatus.SUCCEEDED
    assert submitted_job.progress_summary.finished_iterations_count == 3
    assert saved_state == {"next_page": 4}
    assert (records_after_rollback, procrastinate_jobs_after_rollback) == ([], [])


@pytest.mark.main_case
def test_temporary_error_is_retried_in_same_call_on_engine(engine: AsyncEngine):
    definition = ImportWithSteps(go_on, make_failing_step(TemporaryError(outcome=CallOutcome.UNKNOWN)), finish)

    async def submit_and_run():
        async with make_job_scheduler(engine, definition) as job_scheduler:
            job_id = await submit_and_commit(job_scheduler, engine, ImportWithSteps)
            return await run_submitted_job(job_scheduler, job_id), await read_procrastinate_jobs(engine)

    submitted_job, procrastinate_jobs = asyncio.run(submit_and_run())

    assert [state.next_page for state in definition.received_states] == [1, 2, 2]
    assert submitted_job.status is JobStatus.SUCCEEDED
    assert submitted_job.progress_summary.procrastinate_jobs_count == 2
    assert submitted_job.ending is not None
    assert submitted_job.ending.last_error == LastError(kind=LastErrorKind.TEMPORARY, outcome=CallOutcome.UNKNOWN)
    assert [job["status"] for job in procrastinate_jobs] == ["succeeded", "succeeded"]


@pytest.mark.main_case
def test_submitted_job_that_always_fails_ends_at_limit(engine: AsyncEngine):
    # The default of `job_max_temporary_errors` is 5. A sixth job iteration would find no step.
    definition = ImportWithSteps(*[make_failing_step(TemporaryError(outcome=CallOutcome.UNKNOWN))] * 5)

    async def submit_and_run():
        async with make_job_scheduler(engine, definition) as job_scheduler:
            job_id = await submit_and_commit(job_scheduler, engine, ImportWithSteps)
            return await run_submitted_job(job_scheduler, job_id)

    submitted_job = asyncio.run(submit_and_run())

    assert submitted_job.status is JobStatus.FAILED
    assert submitted_job.ending == JobEnding(
        cause=EndCause.LIMIT,
        limit_name=LimitName.TEMPORARY_ERRORS,
        last_error=LastError(kind=LastErrorKind.TEMPORARY, outcome=CallOutcome.UNKNOWN),
    )
    assert submitted_job.progress_summary.procrastinate_jobs_count == 5


@pytest.mark.main_case
def test_submitted_job_that_waits_for_later_time_goes_on_in_later_call(engine: AsyncEngine):
    usage_guard = CheckingUsageGuard(NotNow(retry_at=datetime.now(UTC) + timedelta(days=30), reason="low-budget"))

    async def run_before_and_after_retry_time():
        async with (
            engine.connect() as connection,
            connection.begin(),
            make_job_scheduler(connection, ImportDeals(), usage_guard=usage_guard) as job_scheduler,
        ):
            job_id = await submit_and_commit(job_scheduler, connection, ImportDeals)
            waiting_job = await run_submitted_job(job_scheduler, job_id)
            # The retry time comes.
            usage_guard.answer = Go()
            await connection.execute(update(waiting_entries).values(due_at=DATABASE_TIME))
            return waiting_job, await run_submitted_job(job_scheduler, job_id)

    waiting_job, ended_job = asyncio.run(run_before_and_after_retry_time())

    assert (waiting_job.status, waiting_job.ending) == (JobStatus.PENDING, None)
    assert (waiting_job.pending_reason, waiting_job.usage_guard_reason) == (PendingReason.USAGE_GUARD, "low-budget")
    assert ended_job.status is JobStatus.SUCCEEDED


@pytest.mark.main_case
def test_example_is_read_with_unknown_field_in_each_model(tmp_path: Path):
    example_paths = write_example_files(
        tmp_path,
        state_text=(
            '{"cursor": {"token": "a"}, "pages": [{"token": "b"}, {}], "cursor_by_list": {"customers": {}},'
            ' "field_of_newer_release": 4, "field_of_newer_release_": 5, "removed_field": 6}'
        ),
    )

    state = check_stored_example(SyncContacts(), **example_paths, state_version=3)

    assert (state.cursor.token, state.field_of_newer_release, state.renamed_field_value) == ("a", 4, 5)
    # The shorter names are those of a field, or among the names that a field reads.
    added_field = {"field_of_newer_release_____": "kept"}
    assert state.model_extra == {"removed_field": 6} | added_field
    assert state.cursor.model_extra == added_field
    assert [page.model_extra for page in state.pages] == [added_field, added_field]
    assert state.cursor_by_list["customers"].model_extra == added_field


@pytest.mark.main_case
def test_read_example_shows_job_iteration_that_builds_model_anew(tmp_path: Path):
    definition = SyncContacts()
    state = check_stored_example(definition, **write_example_files(tmp_path), state_version=3)
    context = JobIterationContext(tenant="acme", job_input=SyncInput(list_id="customers"), call_recorder=CallRecorder())

    copied_result = asyncio.run(definition.copy_cursor(state, context))
    result_built_anew = asyncio.run(definition.build_cursor_anew(state, context))

    check_next_state(state, copied_result.state)
    with pytest.raises(SavedStateFieldError) as error_info:
        check_next_state(state, result_built_anew.state)

    assert error_info.value.field_path == "cursor.field_of_newer_release_____"


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("example_texts", "file_name", "details"),
    [
        pytest.param(
            {"input_text": '{"former_id": "secret"}'},
            "input.json",
            "model: `SyncInput`, problems: `list_id`: missing",
            id="input",
        ),
        pytest.param(
            {"state_text": '{"cursor_by_list": {"secret": {"token": 5}}}'},
            "state.json",
            "model: `SyncState`, problems: `cursor_by_list`: string_type",
            id="state",
        ),
    ],
)
def test_example_that_model_refuses_is_error_without_its_values(
    tmp_path: Path, example_texts: dict[str, str], file_name: str, details: str
):
    with pytest.raises(StoredExampleError) as error_info:
        check_stored_example(SyncContacts(), **write_example_files(tmp_path, **example_texts), state_version=3)

    assert str(error_info.value) == (
        f"The current model refuses a stored example (file: {tmp_path / file_name}, {details})"
    )


@pytest.mark.main_case
def test_example_that_model_cannot_read_after_save_is_error(tmp_path: Path):
    example_paths = write_example_files(tmp_path, state_text='{"nextPage": 5}')

    with pytest.raises(StoredExampleError) as error_info:
        check_stored_example(SyncWithRenamingState(), **example_paths, state_version=3)

    assert str(error_info.value) == (
        "The current model refuses a stored example"
        f" (file: {tmp_path / 'state.json'}, model: `RenamingState`, problems: `nextPage`: missing)"
    )


@pytest.mark.main_case
@pytest.mark.parametrize(
    "definition",
    [
        pytest.param(SyncWithLosingState(), id="own-serializer"),
        pytest.param(SyncWithDroppingState(), id="extra-ignore"),
    ],
)
def test_unknown_field_that_save_loses_is_error(tmp_path: Path, definition: JobDefinition[Any, Any]):
    example_paths = write_example_files(tmp_path, state_text='{"pages": [{"token": "secret"}]}')

    with pytest.raises(StoredExampleError) as error_info:
        check_stored_example(definition, **example_paths, state_version=3)

    assert str(error_info.value) == (
        "An unknown field of the stored state is gone after a save"
        f" (file: {tmp_path / 'state.json'}, field: `pages.field_of_newer_release`)"
    )


# ---- Side cases ----


@pytest.mark.side_case
def test_runner_waits_for_other_dispatch_that_has_submitted_job(engine: AsyncEngine):
    async def run_beside_lock():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            job_id = await insert_waiting_job(engine, job_definition_name="import-contacts")
            async with AsyncSession(engine) as session:
                await session.execute(select(job_records).with_for_update())
                run_task = asyncio.create_task(run_submitted_job(job_scheduler, job_id))
                await wait_for_waiting_lock(engine)
            return await run_task

    submitted_job = asyncio.run(run_beside_lock())

    assert submitted_job.status is JobStatus.SUCCEEDED


@pytest.mark.side_case
def test_temporary_error_is_retried_in_same_call_in_outer_transaction(engine: AsyncEngine):
    # Here only the test runner dispatches after the yield.
    definition = ImportWithSteps(make_failing_step(TemporaryError(outcome=CallOutcome.UNKNOWN)), finish)

    async def submit_and_run():
        async with (
            engine.connect() as connection,
            connection.begin(),
            make_job_scheduler(connection, definition) as job_scheduler,
        ):
            job_id = await submit_and_commit(job_scheduler, connection, ImportWithSteps)
            return await run_submitted_job(job_scheduler, job_id)

    submitted_job = asyncio.run(submit_and_run())

    assert submitted_job.status is JobStatus.SUCCEEDED
    assert submitted_job.progress_summary.procrastinate_jobs_count == 2


@pytest.mark.side_case
def test_error_of_check_is_retried_in_same_call(engine: AsyncEngine):
    async def recover_at_last_try() -> None:
        if len(usage_guard.check_calls) == MAX_DISPATCH_TRIES:
            usage_guard.answer = Go()

    usage_guard = CheckingUsageGuard(ConnectionError("its store is away"), before_answer=recover_at_last_try)

    async def submit_and_run():
        # On a connection, only the test runner dispatches.
        async with (
            engine.connect() as connection,
            connection.begin(),
            make_job_scheduler(connection, ImportDeals(), usage_guard=usage_guard) as job_scheduler,
        ):
            job_id = await submit_and_commit(job_scheduler, connection, ImportDeals)
            return await run_submitted_job(job_scheduler, job_id)

    submitted_job = asyncio.run(submit_and_run())

    assert submitted_job.status is JobStatus.SUCCEEDED
    assert len(usage_guard.check_calls) == MAX_DISPATCH_TRIES


@pytest.mark.side_case
def test_submitted_job_that_is_due_and_never_dispatched_is_error(engine: AsyncEngine):
    usage_guard = CheckingUsageGuard(ConnectionError("its store is away"))

    async def submit_and_run():
        async with (
            engine.connect() as connection,
            connection.begin(),
            make_job_scheduler(connection, ImportDeals(), usage_guard=usage_guard) as job_scheduler,
        ):
            job_id = await submit_and_commit(job_scheduler, connection, ImportDeals)
            await run_submitted_job(job_scheduler, job_id)

    with pytest.raises(JobSchedulerError) as error_info:
        asyncio.run(submit_and_run())

    assert str(error_info.value) == "The submitted job is due and could not be dispatched. The log has the error"
    assert len(usage_guard.check_calls) == MAX_DISPATCH_TRIES


@pytest.mark.side_case
def test_submitted_job_that_has_ended_is_returned_without_run(engine: AsyncEngine):
    async def insert_ended_job_and_run():
        # Its job definition need not be registered any more.
        job_id = await insert_job_record(engine, status="succeeded", end_cause="finished")
        async with make_job_scheduler(engine) as job_scheduler:
            return await run_submitted_job(job_scheduler, job_id)

    submitted_job = asyncio.run(insert_ended_job_and_run())

    assert submitted_job.status is JobStatus.SUCCEEDED
    assert submitted_job.progress_summary.procrastinate_jobs_count == 0


@pytest.mark.side_case
def test_submit_that_is_not_committed_is_not_found(engine: AsyncEngine):
    async def submit_and_run():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler, AsyncSession(engine) as session:
            answer = await submit_import(job_scheduler, session=session)
            assert isinstance(answer, SubmitAccepted)
            with pytest.raises(LookupError) as error_info:
                await run_submitted_job(job_scheduler, answer.job_id)
            return answer.job_id, error_info.value

    job_id, error = asyncio.run(submit_and_run())

    assert error.args == ("No job record has this ID. Commit the submit before the submitted job runs", job_id)


@pytest.mark.side_case
def test_job_scheduler_that_is_not_entered_is_refused(engine: AsyncEngine):
    job_id = UUID("019b6e5c-7d00-7000-8000-000000000001")

    with pytest.raises(SetupError) as error_info:
        asyncio.run(run_submitted_job(make_job_scheduler(engine, ImportContacts()), job_id))

    assert str(error_info.value) == "The job scheduler is not entered yet"


@pytest.mark.side_case
def test_submitted_job_of_unknown_job_definition_is_refused(engine: AsyncEngine):
    async def run_import():
        job_id = await insert_job_record(engine, job_definition_name="import-from-newer-release")
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            await run_submitted_job(job_scheduler, job_id)

    with pytest.raises(SetupError) as error_info:
        asyncio.run(run_import())

    assert str(error_info.value) == (
        "The job definition of the submitted job is not registered (`import-from-newer-release`)"
    )


# The author of a test would otherwise see a submitted job that did not end, without the reason.
@pytest.mark.side_case
def test_error_of_write_reaches_test(engine: AsyncEngine):
    async def submit_and_run():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            job_id = await submit_and_commit(job_scheduler, engine)
            async with engine.begin() as connection:
                # The database refuses the next count.
                await connection.execute(update(job_records).values(finished_iterations_count=LARGEST_BIGINT))
            await run_submitted_job(job_scheduler, job_id)

    with pytest.raises(DBAPIError, match="bigint out of range"):
        asyncio.run(submit_and_run())


# The unknown field would otherwise show up in every later test of the same process.
# Registering the job definition says what is wrong with such a state. An `AttributeError` of the check would hide it.
@pytest.mark.side_case
def test_example_with_dataclass_in_state_is_read(tmp_path: Path):
    example_paths = write_example_files(tmp_path, state_text='{"page_range": {"first_page": 5}}')

    state = check_stored_example(SyncWithDataclassInState(), **example_paths, state_version=3)

    assert state.page_range == PageRange(first_page=5)


@pytest.mark.side_case
def test_check_changes_no_default_of_model(tmp_path: Path):
    state = check_stored_example(SyncContacts(), **write_example_files(tmp_path), state_version=3)

    assert state.cursor.model_extra != {}
    assert SyncState().cursor.model_extra == {}


@pytest.mark.side_case
def test_example_of_other_state_version_is_error(tmp_path: Path):
    # The current model would refuse the state too.
    example_paths = write_example_files(tmp_path, state_text='{"cursor": "former-form"}')

    with pytest.raises(StoredExampleError) as error_info:
        check_stored_example(SyncContacts(), **example_paths, state_version=2)

    assert str(error_info.value) == (
        "The stored state has another schema version than the job definition"
        f" (file: {tmp_path / 'state.json'}, version: 2, current version: 3)"
    )


@pytest.mark.side_case
@pytest.mark.parametrize(
    "file_bytes", [pytest.param(b"{'list_id': 'secret'}", id="other-text"), pytest.param(b"\xff", id="no-text")]
)
def test_file_without_json_is_error(tmp_path: Path, file_bytes: bytes):
    example_paths = write_example_files(tmp_path)
    example_paths["input_path"].write_bytes(file_bytes)

    with pytest.raises(StoredExampleError) as error_info:
        check_stored_example(SyncContacts(), **example_paths, state_version=3)

    assert str(error_info.value) == f"The file of a stored example holds no JSON (file: {tmp_path / 'input.json'})"


@pytest.mark.side_case
def test_missing_file_is_error(tmp_path: Path):
    example_paths = write_example_files(tmp_path)
    example_paths["state_path"].unlink()

    with pytest.raises(StoredExampleError) as error_info:
        check_stored_example(SyncContacts(), **example_paths, state_version=3)

    assert str(error_info.value) == (
        f"The file of a stored example cannot be read (file: {tmp_path / 'state.json'}, error class: FileNotFoundError)"
    )
