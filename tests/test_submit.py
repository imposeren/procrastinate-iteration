"""Tests of the submit, in the caller's transaction and in one of its own.

Docs: architecture/jobs/submit.md
Docs: architecture/jobs/interfaces.md#the-forms-of-submit
Docs: behavior/jobs.md#starting-the-same-work-again
"""

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple
from uuid import UUID

import pytest
from pydantic import Field, ValidationError
from sqlalchemy import URL, RowMapping, insert, select, update
from sqlalchemy.exc import DataError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from typing_extensions import override

from crm_jobs import ImportContacts, ImportInput, ImportNotes, ImportState, ImportWatchedContacts
from database_rows import insert_job_record, read_rows_of, wait_for_waiting_lock
from job_runs import SHORT_USAGE_GUARD_TIME_SETTINGS, make_job_scheduler, submit_import
from procrastinate_iteration._internal.storage.tables import (
    DATABASE_TIME,
    job_records,
    permits,
    waiting_entries,
    wake_ups,
)
from procrastinate_iteration.definitions import (
    Finish,
    InputModel,
    IterationResult,
    JobDefinition,
    JobIterationContext,
    JobKind,
    ResourceUses,
    StateModel,
    job_iteration,
)
from procrastinate_iteration.errors import (
    CostDoesNotFitError,
    IsolationLevelError,
    SavedStateFieldError,
    SetupError,
)
from procrastinate_iteration.scheduler import JobScheduler
from procrastinate_iteration.submitted_jobs import SubmitAccepted, SubmitAnswer, SubmitDeclined
from procrastinate_iteration.testing import AlwaysGoUsageGuard
from procrastinate_iteration.usage_guard import Caller, CostEstimate, UsageItem
from times import WAIT_TIMEOUT_S

IN_BOTH_FORMS = pytest.mark.parametrize(
    "use_caller_session", [pytest.param(True, id="caller-session"), pytest.param(False, id="own-transaction")]
)

TEXT_REFUSED_BY_POSTGRESQL = "\0"
"""A text that PostgreSQL cannot hold, since it has a NUL character."""


class SubmitRows(NamedTuple):
    """The rows that submits leave in the database."""

    job_records: Sequence[RowMapping]
    entries: Sequence[RowMapping]
    """The waiting list."""


NO_ROWS = SubmitRows(job_records=[], entries=[])


class HostAppError(Exception):
    pass


class NotesInput(InputModel):
    list_id: str = "customers"


class RecordingUsageGuard(AlwaysGoUsageGuard):
    """Notes what `estimate` is asked, and gives the answer that the test sets."""

    def __init__(self, cost_estimate: CostEstimate) -> None:
        self.cost_estimate = cost_estimate
        # The tenant, the `Caller` and the usage items of each call
        self.estimate_calls: list[tuple[str, Caller, Sequence[UsageItem]]] = []

    @override
    async def estimate(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> CostEstimate:
        self.estimate_calls.append((tenant, caller, items))
        return self.cost_estimate


class FailingUsageGuard(AlwaysGoUsageGuard):
    @override
    async def estimate(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> CostEstimate:
        raise HostAppError("the usage guard failed")


class HangingUsageGuard(AlwaysGoUsageGuard):
    """Never answers whether a cost fits."""

    @override
    async def estimate(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> CostEstimate:
        await asyncio.Event().wait()
        return CostEstimate(fits=True)


class RecordingPublishingHook:
    """A publishing hook that notes each call, with whether its session sees the job record that the call is about."""

    def __init__(self) -> None:
        # The job's ID, its tenant, and whether the session saw its job record, for each call
        self.calls: list[tuple[UUID, str, bool]] = []

    async def __call__(self, *, job_id: UUID, tenant: str, session: AsyncSession) -> None:
        found_job_id = await session.scalar(select(job_records.c.id).where(job_records.c.id == job_id))
        self.calls.append((job_id, tenant, found_job_id == job_id))


async def fail_in_hook(*, job_id: UUID, tenant: str, session: AsyncSession) -> None:
    raise HostAppError("the hook failed")


class ImportWithFailingTarget(ImportContacts):
    @override
    def get_target(self, job_input: ImportInput) -> str:
        raise HostAppError("the target failed")


class ImportWithFailingUsageItems(ImportContacts):
    @override
    async def get_job_usage_items(
        self, tenant: str, job_input: ImportInput, session: AsyncSession
    ) -> Sequence[UsageItem]:
        raise HostAppError("the usage items failed")


class ImportWithFailingFirstState(ImportContacts):
    @override
    def make_first_state(self, job_input: ImportInput) -> ImportState:
        raise HostAppError("the first state failed")


class ImportWithMisspelledFirstState(ImportContacts):
    @override
    def make_first_state(self, job_input: ImportInput) -> ImportState:
        return ImportState.model_validate({"nxt_page": 1})


class CursorState(StateModel):
    cursor: str = "start"


class ImportWithFirstStateOfOtherModel(ImportContacts):
    @override
    def make_first_state(self, job_input: ImportInput) -> Any:
        return CursorState()


class HalfRenamedState(StateModel):
    """Reads only the new name of its field, and still writes the old one."""

    next_page: int = Field(default=1, validation_alias="nextPage")


class ImportWithHalfRenamedField(JobDefinition[ImportInput, HalfRenamedState]):
    name = "import-with-half-renamed-field"
    kind = JobKind.LATENCY_SENSITIVE
    state_version = 1
    running_time_limit_seconds = 300

    def get_target(self, job_input: ImportInput) -> str:
        return job_input.list_id

    def get_resources(self, tenant: str, job_input: ImportInput) -> ResourceUses:
        return ResourceUses()

    def make_first_state(self, job_input: ImportInput) -> HalfRenamedState:
        return HalfRenamedState()

    @job_iteration(idempotent=True)
    async def import_page(
        self, state: HalfRenamedState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[HalfRenamedState]:
        return Finish(state)


class ImportWithWrongFirstState(ImportContacts):
    @override
    def make_first_state(self, job_input: ImportInput) -> ImportState:
        return ImportState().model_copy(update={"next_page": "first"})


async def submit_and_commit(
    job_scheduler: JobScheduler,
    bind: AsyncEngine | AsyncConnection,
    *,
    use_caller_session: bool,
    **submit_arguments: Any,
) -> SubmitAnswer:
    """Submit in one of the two forms, and commit the caller's session when there is one."""
    if not use_caller_session:
        return await submit_import(job_scheduler, **submit_arguments)
    async with AsyncSession(bind) as session, session.begin():
        return await submit_import(job_scheduler, session=session, **submit_arguments)


async def read_job_records_and_entries(engine: AsyncEngine) -> SubmitRows:
    """Return what submits left, as another transaction sees it."""
    return SubmitRows(
        job_records=await read_rows_of(engine, job_records), entries=await read_rows_of(engine, waiting_entries)
    )


# ---- Main cases ----


@pytest.mark.main_case
@IN_BOTH_FORMS
def test_accepted_submit_leaves_job_record_and_entry(engine: AsyncEngine, use_caller_session: bool):
    async def submit_and_read():
        # On a connection, no dispatch follows and changes the rows.
        async with (
            engine.connect() as connection,
            connection.begin(),
            make_job_scheduler(connection, ImportWatchedContacts()) as job_scheduler,
        ):
            answer = await submit_and_commit(
                job_scheduler,
                connection,
                use_caller_session=use_caller_session,
                definition_class=ImportWatchedContacts,
                tenant="acme",
                job_input=ImportInput(list_id="partners", page_count=3),
                request_id="request-1",
            )
            records = (await connection.execute(select(job_records))).mappings().all()
            entries = (await connection.execute(select(waiting_entries))).mappings().all()
        return answer, records, entries

    answer, records, entries = asyncio.run(submit_and_read())

    assert isinstance(answer, SubmitAccepted)
    [record] = records
    # Every column that the assertion below does not name is null, zero or false in a new job record.
    filled_values = {name: value for name, value in record.items() if value is not None and value != 0}
    submitted_at = filled_values.pop("submitted_at")
    assert filled_values == {
        "id": answer.job_id,
        "job_definition_name": "import-watched-contacts",
        "tenant": "acme",
        "kind": "latency-sensitive",
        "queue": "procrastinate_iteration.latency",
        "target": "partners",
        "is_watched": True,
        "request_id": "request-1",
        "status": "pending",
        "job_input": {"list_id": "partners", "page_count": 3},
        "saved_state": {"next_page": 1},
        "state_version": 1,
    }
    assert entries == [
        {
            "job_id": answer.job_id,
            "tenant": "acme",
            "kind": "latency-sensitive",
            "entered_at": submitted_at,
            "due_at": submitted_at,
        }
    ]


@pytest.mark.main_case
@IN_BOTH_FORMS
def test_submit_on_target_of_unfinished_job_is_declined(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture, use_caller_session: bool
):
    async def submit_twice():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            first_answer = await submit_import(job_scheduler, tenant="acme")
            with caplog.at_level(logging.INFO, logger="procrastinate_iteration"):
                second_answer = await submit_and_commit(
                    job_scheduler, engine, use_caller_session=use_caller_session, tenant="acme"
                )
        return first_answer, second_answer, await read_job_records_and_entries(engine)

    first_answer, second_answer, rows = asyncio.run(submit_twice())

    assert isinstance(first_answer, SubmitAccepted)
    assert second_answer == SubmitDeclined(earlier_job_id=first_answer.job_id)
    assert [record["id"] for record in rows.job_records] == [first_answer.job_id]
    # The first one was dispatched, and the second one left no entry.
    assert rows.entries == []
    assert caplog.record_tuples == [
        (
            "procrastinate_iteration",
            logging.INFO,
            (
                "Declined a submit of `import-contacts` for the tenant acme: the submitted job"
                f" {first_answer.job_id} on the same target has not ended"
            ),
        )
    ]


@pytest.mark.main_case
def test_submit_on_target_of_running_job_is_declined(engine: AsyncEngine):
    async def insert_and_submit():
        running_job_id = await insert_job_record(engine, status="running")
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            return running_job_id, await submit_import(job_scheduler)

    running_job_id, answer = asyncio.run(insert_and_submit())

    assert answer == SubmitDeclined(earlier_job_id=running_job_id)


@pytest.mark.main_case
@pytest.mark.parametrize(
    "submit_arguments",
    [
        pytest.param({"tenant": "globex"}, id="other-tenant"),
        pytest.param({"definition_class": ImportNotes}, id="other-job-definition"),
        pytest.param({"job_input": ImportInput(list_id="")}, id="other-target"),
    ],
)
def test_submit_beside_unfinished_job_is_accepted(engine: AsyncEngine, submit_arguments: dict[str, Any]):
    async def submit_twice():
        async with make_job_scheduler(engine, ImportContacts(), ImportNotes()) as job_scheduler:
            await submit_import(job_scheduler)
            return await submit_import(job_scheduler, **submit_arguments)

    answer = asyncio.run(submit_twice())

    assert isinstance(answer, SubmitAccepted)


@pytest.mark.main_case
def test_target_is_free_again_after_end_of_earlier_job(engine: AsyncEngine):
    async def end_job_and_submit():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            await submit_import(job_scheduler)
            async with engine.begin() as connection:
                await connection.execute(update(job_records).values(status="succeeded"))
            return await submit_import(job_scheduler)

    answer = asyncio.run(end_job_and_submit())

    assert isinstance(answer, SubmitAccepted)


@pytest.mark.main_case
def test_one_of_two_submits_at_same_time_is_accepted(engine: AsyncEngine):
    async def submit_during_open_transaction():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler, AsyncSession(engine) as session:
            first_answer = await submit_import(job_scheduler, session=session)
            second_submit = asyncio.create_task(submit_import(job_scheduler))
            await wait_for_waiting_lock(engine)
            await session.commit()
            return first_answer, await second_submit

    first_answer, second_answer = asyncio.run(submit_during_open_transaction())

    assert isinstance(first_answer, SubmitAccepted)
    assert second_answer == SubmitDeclined(earlier_job_id=first_answer.job_id)


@pytest.mark.main_case
def test_submit_that_waited_for_rolled_back_one_is_accepted(engine: AsyncEngine):
    async def submit_during_open_transaction():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler, AsyncSession(engine) as session:
            await submit_import(job_scheduler, session=session)
            second_submit = asyncio.create_task(submit_import(job_scheduler))
            await wait_for_waiting_lock(engine)
            await session.rollback()
            return await second_submit

    answer = asyncio.run(submit_during_open_transaction())

    assert isinstance(answer, SubmitAccepted)


@pytest.mark.main_case
def test_submit_in_session_is_saved_only_by_caller(engine: AsyncEngine):
    async def submit_and_roll_back():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler, AsyncSession(engine) as session:
            answer = await submit_import(job_scheduler, session=session)
            rows_before_end = await read_job_records_and_entries(engine)
            await session.rollback()
        return answer, rows_before_end, await read_job_records_and_entries(engine)

    answer, rows_before_end, rows_after_rollback = asyncio.run(submit_and_roll_back())

    assert isinstance(answer, SubmitAccepted)
    assert rows_before_end == NO_ROWS
    assert rows_after_rollback == NO_ROWS


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("definition", "scheduler_arguments", "message", "use_caller_session"),
    [
        pytest.param(ImportWithFailingTarget(), {}, "the target failed", False, id="target-own-transaction"),
        pytest.param(
            ImportWithFailingUsageItems(), {}, "the usage items failed", False, id="usage-items-own-transaction"
        ),
        pytest.param(
            ImportNotes(),
            {"usage_guard": FailingUsageGuard()},
            "the usage guard failed",
            False,
            id="usage-guard-own-transaction",
        ),
        pytest.param(
            ImportWithFailingFirstState(), {}, "the first state failed", False, id="first-state-own-transaction"
        ),
        pytest.param(
            ImportWatchedContacts(),
            {"publishing_hook": fail_in_hook},
            "the hook failed",
            False,
            id="hook-own-transaction",
        ),
        pytest.param(
            ImportWatchedContacts(),
            {"publishing_hook": fail_in_hook},
            "the hook failed",
            True,
            id="hook-caller-session",
        ),
    ],
)
def test_error_of_host_app_reaches_caller_and_leaves_nothing(
    engine: AsyncEngine,
    definition: ImportContacts,
    scheduler_arguments: dict[str, Any],
    message: str,
    use_caller_session: bool,
):
    async def submit_and_read():
        async with make_job_scheduler(engine, definition, **scheduler_arguments) as job_scheduler:
            with pytest.raises(HostAppError) as error_info:
                await submit_and_commit(
                    job_scheduler, engine, use_caller_session=use_caller_session, definition_class=type(definition)
                )
        return str(error_info.value), await read_job_records_and_entries(engine)

    raised_text, rows = asyncio.run(submit_and_read())

    assert raised_text == message
    assert rows == NO_ROWS


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("isolation_level", "message"),
    [
        pytest.param(
            "REPEATABLE READ",
            "The caller's session does not have the isolation level READ COMMITTED",
            id="repeatable-read",
        ),
        pytest.param(
            "AUTOCOMMIT",
            "The caller's session is in autocommit mode, so it has no transaction to join",
            id="autocommit",
        ),
    ],
)
def test_session_without_read_committed_transaction_is_refused(
    engine: AsyncEngine, database_url: URL, isolation_level: Any, message: str
):
    engine_of_caller = create_async_engine(database_url, isolation_level=isolation_level, poolclass=NullPool)

    async def submit_and_read():
        async with (
            make_job_scheduler(engine, ImportContacts()) as job_scheduler,
            AsyncSession(engine_of_caller) as session,
        ):
            with pytest.raises(IsolationLevelError) as error_info:
                await submit_import(job_scheduler, session=session)
        return str(error_info.value), await read_job_records_and_entries(engine)

    raised_text, rows = asyncio.run(submit_and_read())

    assert raised_text == message
    assert rows == NO_ROWS


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("definition", "field_path"),
    [
        pytest.param(ImportWithMisspelledFirstState(), "nxt_page", id="misspelled-name"),
        pytest.param(ImportWithFirstStateOfOtherModel(), "cursor", id="state-of-other-model"),
        pytest.param(ImportWithHalfRenamedField(), "next_page", id="written-name-is-not-read"),
    ],
)
def test_unknown_field_in_first_state_is_refused(
    engine: AsyncEngine, definition: JobDefinition[Any, Any], field_path: str
):
    async def submit():
        async with make_job_scheduler(engine, definition) as job_scheduler:
            await submit_import(job_scheduler, definition_class=type(definition))

    with pytest.raises(SavedStateFieldError) as error_info:
        asyncio.run(submit())

    assert error_info.value.field_path == field_path


@pytest.mark.main_case
def test_usage_guard_is_asked_for_cost_of_new_job(engine: AsyncEngine):
    usage_guard = RecordingUsageGuard(CostEstimate(fits=True))

    async def submit():
        async with make_job_scheduler(engine, ImportNotes(), usage_guard=usage_guard) as job_scheduler:
            return await submit_import(
                job_scheduler, definition_class=ImportNotes, tenant="acme", job_input=ImportInput(page_count=12)
            )

    answer = asyncio.run(submit())

    assert isinstance(answer, SubmitAccepted)
    assert usage_guard.estimate_calls == [
        (
            "acme",
            Caller(is_latency_sensitive=True, key=str(answer.job_id)),
            [UsageItem(operation_code="crm.notes_page", count=12)],
        )
    ]


@pytest.mark.main_case
def test_cost_that_does_not_fit_raises_and_leaves_nothing(engine: AsyncEngine):
    cost_summary = {"calls": 12}
    usage_guard = RecordingUsageGuard(CostEstimate(fits=False, summary=cost_summary))

    async def submit_and_read():
        async with make_job_scheduler(engine, ImportNotes(), usage_guard=usage_guard) as job_scheduler:
            with pytest.raises(CostDoesNotFitError) as error_info:
                await submit_import(job_scheduler, definition_class=ImportNotes)
        return error_info.value.cost_summary, await read_job_records_and_entries(engine)

    raised_cost_summary, rows = asyncio.run(submit_and_read())

    assert raised_cost_summary == cost_summary
    assert rows == NO_ROWS


@pytest.mark.main_case
def test_hook_hears_only_of_accepted_submit_of_watched_job(engine: AsyncEngine):
    publishing_hook = RecordingPublishingHook()

    async def submit_watched_twice_and_unwatched():
        async with make_job_scheduler(
            engine, ImportContacts(), ImportWatchedContacts(), publishing_hook=publishing_hook
        ) as job_scheduler:
            answer = await submit_import(job_scheduler, definition_class=ImportWatchedContacts, tenant="acme")
            await submit_import(job_scheduler, definition_class=ImportWatchedContacts, tenant="acme")
            await submit_import(job_scheduler, tenant="acme")
        return answer

    answer = asyncio.run(submit_watched_twice_and_unwatched())

    assert isinstance(answer, SubmitAccepted)
    assert publishing_hook.calls == [(answer.job_id, "acme", True)]


@pytest.mark.main_case
def test_submit_in_own_transaction_is_dispatched_before_answer(engine: AsyncEngine):
    async def submit_and_read():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            answer = await submit_import(job_scheduler)
            return answer, await read_rows_of(engine, permits)

    answer, permit_rows = asyncio.run(submit_and_read())

    assert isinstance(answer, SubmitAccepted)
    assert [permit["job_id"] for permit in permit_rows] == [answer.job_id]


@pytest.mark.main_case
def test_submit_in_session_is_dispatched_after_commit_of_caller(engine: AsyncEngine):
    async def submit_commit_and_leave():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler, AsyncSession(engine) as session:
            answer = await submit_import(job_scheduler, session=session)
            permits_before_commit = await read_rows_of(engine, permits)
            await session.commit()
        # Leaving waited for the dispatch.
        return answer, permits_before_commit, await read_rows_of(engine, permits)

    answer, permits_before_commit, permits_after_leaving = asyncio.run(submit_commit_and_leave())

    assert isinstance(answer, SubmitAccepted)
    assert permits_before_commit == []
    assert [permit["job_id"] for permit in permits_after_leaving] == [answer.job_id]


# ---- Side cases ----


@pytest.mark.side_case
def test_declined_submit_names_newest_of_several_earlier_jobs(engine: AsyncEngine):
    async def insert_and_submit():
        newest_job_id = await insert_job_record(engine, submitted_at=datetime(2026, 12, 30, 12, 0, tzinfo=UTC))
        await insert_job_record(engine, submitted_at=datetime(2026, 12, 30, 11, 0, tzinfo=UTC))
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            return newest_job_id, await submit_import(job_scheduler)

    newest_job_id, answer = asyncio.run(insert_and_submit())

    assert answer == SubmitDeclined(earlier_job_id=newest_job_id)


@pytest.mark.side_case
def test_error_leaves_transaction_of_caller_open(engine: AsyncEngine):
    async def submit_after_own_change():
        async with (
            make_job_scheduler(engine, ImportWatchedContacts(), publishing_hook=fail_in_hook) as job_scheduler,
            AsyncSession(engine) as session,
        ):
            await session.execute(insert(wake_ups).values(tenant="acme", due_at=DATABASE_TIME))
            with pytest.raises(HostAppError):
                await submit_import(job_scheduler, definition_class=ImportWatchedContacts, session=session)
            return (await session.scalars(select(wake_ups.c.tenant))).all()

    tenants_of_wake_ups = asyncio.run(submit_after_own_change())

    assert tenants_of_wake_ups == ["acme"]


@pytest.mark.side_case
def test_submit_of_unregistered_job_definition_is_refused(engine: AsyncEngine):
    async def submit():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            await submit_import(job_scheduler, definition_class=ImportNotes)

    with pytest.raises(SetupError) as error_info:
        asyncio.run(submit())

    assert str(error_info.value) == "The job definition is not registered (`ImportNotes`)"


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("job_input", "error_type"),
    [
        pytest.param(NotesInput(), "model_type", id="other-model"),
        pytest.param(ImportInput().model_copy(update={"page_count": "all"}), "int_parsing", id="wrong-value"),
    ],
)
def test_refused_input_raises(engine: AsyncEngine, job_input: InputModel, error_type: str):
    async def submit():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            await submit_import(job_scheduler, job_input=job_input)

    with pytest.raises(ValidationError) as error_info:
        asyncio.run(submit())

    assert [error["type"] for error in error_info.value.errors()] == [error_type]


@pytest.mark.side_case
def test_error_of_database_that_refuses_target_reaches_caller(engine: AsyncEngine):
    async def submit():
        async with make_job_scheduler(engine, ImportContacts()) as job_scheduler:
            await submit_import(job_scheduler, job_input=ImportInput(list_id=TEXT_REFUSED_BY_POSTGRESQL))

    with pytest.raises(DataError):
        asyncio.run(submit())


@pytest.mark.side_case
def test_first_state_with_wrong_value_is_refused(engine: AsyncEngine):
    async def submit():
        async with make_job_scheduler(engine, ImportWithWrongFirstState()) as job_scheduler:
            await submit_import(job_scheduler, definition_class=ImportWithWrongFirstState)

    with pytest.raises(ValidationError) as error_info:
        asyncio.run(submit())

    assert [error["loc"] for error in error_info.value.errors()] == [("next_page",)]


@pytest.mark.side_case
def test_estimate_over_its_time_raises_and_leaves_nothing(engine: AsyncEngine):
    async def submit_and_read():
        async with (
            asyncio.timeout(WAIT_TIMEOUT_S),
            make_job_scheduler(
                engine,
                ImportNotes(),
                usage_guard=HangingUsageGuard(),
                settings=SHORT_USAGE_GUARD_TIME_SETTINGS,
            ) as job_scheduler,
        ):
            with pytest.raises(TimeoutError) as error_info:
                await submit_import(job_scheduler, definition_class=ImportNotes)
        return str(error_info.value), await read_job_records_and_entries(engine)

    raised_text, rows = asyncio.run(submit_and_read())

    assert raised_text == "The usage guard took longer than 0.1 seconds for a call"
    assert rows == NO_ROWS


@pytest.mark.side_case
def test_job_definition_without_usage_items_has_no_cost_check(engine: AsyncEngine):
    usage_guard = RecordingUsageGuard(CostEstimate(fits=False))

    async def submit():
        async with make_job_scheduler(engine, ImportContacts(), usage_guard=usage_guard) as job_scheduler:
            return await submit_import(job_scheduler)

    answer = asyncio.run(submit())

    assert isinstance(answer, SubmitAccepted)
    assert usage_guard.estimate_calls == []
