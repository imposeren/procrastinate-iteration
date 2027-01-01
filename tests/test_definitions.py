"""Tests of the base models of a job definition's input and saved state, and of its base methods.

Docs: architecture/jobs/releases.md#the-base-models
Docs: architecture/jobs/interfaces.md#what-a-job-definition-supplies
"""

import asyncio

import pytest
from pydantic import ValidationError
from typing_extensions import override

from procrastinate_iteration.definitions import (
    Continue,
    Finish,
    InputModel,
    JobDefinition,
    JobIterationContext,
    JobKind,
    ResourceUses,
    StateModel,
    job_iteration,
)
from procrastinate_iteration.errors import SetupError
from procrastinate_iteration.usage_guard import CallRecorder


class ImportInput(InputModel):
    account_id: str


JOB_INPUT = ImportInput(account_id="a1")


class Cursor(StateModel):
    page_token: str


class ImportState(StateModel):
    cursor: Cursor
    imported_count: int = 0


FIRST_STATE = ImportState(cursor=Cursor(page_token=""))


class ImportContacts(JobDefinition[ImportInput, ImportState]):
    name = "import-contacts"
    kind = JobKind.LATENCY_SENSITIVE
    state_version = 1
    running_time_limit_seconds = 300

    def get_target(self, job_input: ImportInput) -> str:
        return job_input.account_id

    def get_resources(self, tenant: str, job_input: ImportInput) -> ResourceUses:
        return ResourceUses()

    def make_first_state(self, job_input: ImportInput) -> ImportState:
        return ImportState(cursor=Cursor(page_token=""))

    @job_iteration(idempotent=True)
    async def import_page(
        self, state: ImportState, context: JobIterationContext[ImportInput]
    ) -> Continue[ImportState] | Finish[ImportState]:
        return Finish(state.model_copy(update={"imported_count": state.imported_count + 1}))


# ---- Main cases ----


@pytest.mark.main_case
def test_input_model_drops_field_of_newer_release():
    job_input = ImportInput.model_validate_json('{"account_id": "a1", "added_later": 5}')

    assert job_input == ImportInput(account_id="a1")


@pytest.mark.main_case
def test_state_model_keeps_fields_of_newer_release_through_changed_copy_and_save():
    stored_state_json = '{"cursor": {"page_token": "p1", "added_in_cursor": 7}, "imported_count": 0, "added_later": 5}'

    state = ImportState.model_validate_json(stored_state_json)
    next_state = state.model_copy(update={"imported_count": 2})
    saved_state = ImportState.model_validate_json(next_state.model_dump_json())

    assert saved_state.model_dump() == {
        "cursor": {"page_token": "p1", "added_in_cursor": 7},
        "imported_count": 2,
        "added_later": 5,
    }


@pytest.mark.main_case
def test_base_pick_iteration_returns_only_job_iteration_bound_to_instance():
    definition = ImportContacts()
    context = JobIterationContext(tenant="t1", job_input=JOB_INPUT, call_recorder=CallRecorder())

    picked_iteration = definition.pick_iteration(FIRST_STATE, JOB_INPUT)

    async def run_picked() -> Continue[ImportState] | Finish[ImportState]:
        return await picked_iteration(FIRST_STATE, context)

    result = asyncio.run(run_picked())

    assert picked_iteration == definition.import_page
    assert result.state.imported_count == 1


@pytest.mark.main_case
def test_message_of_refused_input_does_not_show_its_values():
    with pytest.raises(ValidationError) as error_info:
        ImportInput.model_validate({"account_id": 7000})

    assert "7000" not in str(error_info.value)


# ---- Side cases ----


# A host app's test calls the marked method directly.
@pytest.mark.side_case
def test_job_iteration_returns_method_unchanged():
    async def import_page(state: ImportState, context: JobIterationContext[ImportInput]) -> Finish[ImportState]:
        return Finish(state)

    marked_method = job_iteration(idempotent=True)(import_page)

    assert marked_method is import_page


@pytest.mark.side_case
def test_base_pick_iteration_refuses_override_without_mark():
    class ImportFast(ImportContacts):
        @override
        async def import_page(
            self, state: ImportState, context: JobIterationContext[ImportInput]
        ) -> Continue[ImportState] | Finish[ImportState]:
            return Finish(state)

    with pytest.raises(SetupError) as error_info:
        ImportFast().pick_iteration(FIRST_STATE, JOB_INPUT)

    assert str(error_info.value) == (
        "The base `pick_iteration` needs exactly one method marked with `job_iteration`"
        f" (`{ImportFast.__qualname__}` has 0)"
    )


@pytest.mark.side_case
def test_base_pick_iteration_refuses_several_job_iterations():
    class ImportTwice(ImportContacts):
        @job_iteration(idempotent=True)
        async def import_notes(
            self, state: ImportState, context: JobIterationContext[ImportInput]
        ) -> Finish[ImportState]:
            return Finish(state)

    with pytest.raises(SetupError) as error_info:
        ImportTwice().pick_iteration(FIRST_STATE, JOB_INPUT)

    assert str(error_info.value) == (
        "The base `pick_iteration` needs exactly one method marked with `job_iteration`"
        f" (`{ImportTwice.__qualname__}` has 2)"
    )


@pytest.mark.side_case
def test_finish_refuses_reason_of_wrong_type():
    with pytest.raises(TypeError) as error_info:
        Finish(FIRST_STATE, reason=404)  # pyrefly: ignore[bad-argument-type]

    assert str(error_info.value) == "`reason` has to be of the type `str` or None, not `int`"
