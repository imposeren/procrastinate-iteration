"""Tests of the error classes: their texts, which end up in a host app's logs, and their copies.

Docs: architecture/jobs/retries-and-limits.md#typed-errors
"""

import copy
import dataclasses
import inspect
import pickle
import pkgutil
from collections.abc import Callable
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

import procrastinate_iteration
from procrastinate_iteration._internal.host_app_calls.change_publisher import PublishingHookError
from procrastinate_iteration._internal.host_app_calls.host_code import HostCodeOverrunError
from procrastinate_iteration._internal.migrate.migrate import MigrationError
from procrastinate_iteration._internal.storage.job_records import JobRecordInUseError
from procrastinate_iteration._internal.storage.stored_models import ModelRefusalError
from procrastinate_iteration.errors import (
    CallOutcome,
    CostDoesNotFitError,
    DatabaseNotMigratedError,
    DatabaseUnreachableError,
    ExternalCallError,
    PermanentError,
    ProcrastinateIterationError,
    RateLimitedError,
    SavedStateFieldError,
    SetupError,
    TemporaryError,
    ThrottleScope,
)
from procrastinate_iteration.testing import StoredExampleError
from procrastinate_iteration.usage_guard import RecordedCall

PACKAGE_ERRORS = [
    DatabaseUnreachableError(error_class_name="OperationalError"),
    DatabaseNotMigratedError(incomplete_schema="procrastinate_iteration"),
    CostDoesNotFitError(cost_summary={"budget": "budget of Ann"}),
    SavedStateFieldError(field_path="cursor.tokn"),
    SetupError("The job scheduler cannot be entered", details="the queue `imports` is not served"),
    StoredExampleError(
        "An unknown field of the stored state is gone after a save",
        path=Path("examples/state.json"),
        details="field: `cursor.tokn`",
    ),
]
INTERNAL_ERRORS = [
    ModelRefusalError(model_name="ImportState", problems=("`cursor`: missing", "not_json")),
    MigrationError("The database cannot be reached with this address", details="error class: OperationalError"),
    HostCodeOverrunError(timeout_seconds=2.5),
    PublishingHookError(hook_error=ValueError("The hook failed")),
    JobRecordInUseError(),
]
TYPED_ERRORS = [
    RateLimitedError(scope=ThrottleScope.TENANT, retry_after=timedelta(seconds=90)),
    TemporaryError(outcome=CallOutcome.UNKNOWN),
    PermanentError(reason="document-deleted", item_name="Letter to Ann"),
]


def copy_through_pickle(error: Exception) -> Exception:
    return pickle.loads(pickle.dumps(error))


def get_comparable_attributes(error: Exception) -> dict[str, object]:
    """Return the attributes, with the type and the text of each exception, since two exceptions are never equal."""
    return {
        name: (type(value), str(value)) if isinstance(value, Exception) else value
        for name, value in vars(error).items()
    }


def find_error_classes_of_package() -> set[type[Exception]]:
    """Return the exception classes that the package's modules define, private ones included."""
    module_names = [
        module_info.name
        for module_info in pkgutil.walk_packages(procrastinate_iteration.__path__, "procrastinate_iteration.")
        # Its import would run the command.
        if module_info.name != "procrastinate_iteration.__main__"
    ]
    return {
        member
        for module_name in module_names
        for _, member in inspect.getmembers(import_module(module_name), inspect.isclass)
        if issubclass(member, Exception) and member.__module__ == module_name
    }


# ---- Main cases ----


@pytest.mark.main_case
def test_permanent_error_keeps_item_name_out_of_text():
    error = PermanentError(reason="document-deleted", item_name="Letter to Ann")

    assert error.item_name == "Letter to Ann"
    assert str(error) == (
        "The call to the external service can never succeed (reason: document-deleted, outcome: no-effect)"
    )


@pytest.mark.main_case
def test_cost_error_keeps_cost_summary_out_of_text():
    error = CostDoesNotFitError(cost_summary={"budget": "budget of Ann"})

    assert error.cost_summary == {"budget": "budget of Ann"}
    assert str(error) == "The cost of the submitted job does not fit what is left of its budgets"


# ---- Side cases ----


@pytest.mark.side_case
def test_rate_limited_error_names_wait_time_of_service():
    error = RateLimitedError(scope=ThrottleScope.TENANT, retry_after=timedelta(seconds=90))

    assert str(error) == (
        "The external service refused the call because of a rate limit"
        " (scope: tenant, retry after: 0:01:30, outcome: no-effect)"
    )


@pytest.mark.side_case
def test_rate_limited_error_says_that_service_gave_no_wait_time():
    error = RateLimitedError(scope=ThrottleScope.SERVICE, outcome=CallOutcome.UNKNOWN)

    assert str(error) == (
        "The external service refused the call because of a rate limit"
        " (scope: service, retry after: not given, outcome: unknown)"
    )


@pytest.mark.side_case
def test_setup_error_adds_details_to_message():
    error = SetupError("The job scheduler cannot be entered", details="the queue `imports` is not served")

    assert error.args == ("The job scheduler cannot be entered",)
    assert error.details == "the queue `imports` is not served"
    assert str(error) == "The job scheduler cannot be entered (the queue `imports` is not served)"


@pytest.mark.side_case
def test_first_argument_is_same_for_other_values():
    # An error tracker groups by this text.
    error = PermanentError(reason="document-deleted")
    other_error = PermanentError(reason="access-taken-back", outcome=CallOutcome.UNKNOWN)

    assert error.args == other_error.args == ("The call to the external service can never succeed",)


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("error_class", "arguments", "error_text"),
    [
        pytest.param(
            RateLimitedError,
            {"scope": "tenant"},
            "`scope` has to be of the type `ThrottleScope`, not `str`",
            id="scope",
        ),
        pytest.param(
            RateLimitedError,
            {"scope": ThrottleScope.TENANT, "retry_after": 90},
            "`retry_after` has to be of the type `timedelta` or None, not `int`",
            id="retry-after",
        ),
        pytest.param(
            RateLimitedError,
            {"scope": ThrottleScope.TENANT, "outcome": "unknown"},
            "`outcome` has to be of the type `CallOutcome`, not `str`",
            id="outcome-of-rate-limited-error",
        ),
        pytest.param(
            TemporaryError,
            {"outcome": None},
            "`outcome` has to be of the type `CallOutcome`, not `NoneType`",
            id="outcome-of-temporary-error",
        ),
        pytest.param(PermanentError, {"reason": 404}, "`reason` has to be of the type `str`, not `int`", id="reason"),
        pytest.param(
            PermanentError,
            {"reason": "document-deleted", "item_name": 7},
            "`item_name` has to be of the type `str` or None, not `int`",
            id="item-name",
        ),
        pytest.param(
            PermanentError,
            {"reason": "document-deleted", "outcome": "unknown"},
            "`outcome` has to be of the type `CallOutcome`, not `str`",
            id="outcome-of-permanent-error",
        ),
    ],
)
def test_typed_error_refuses_argument_of_wrong_type(
    error_class: type[ExternalCallError], arguments: dict[str, Any], error_text: str
):
    with pytest.raises(TypeError) as error_info:
        error_class(**arguments)

    assert str(error_info.value) == error_text


# A host app that catches the base would miss an error class without it.
@pytest.mark.side_case
def test_every_error_class_of_package_extends_its_base():
    error_classes = find_error_classes_of_package()

    # One public and one private class show that the search finds both kinds.
    assert {SetupError, JobRecordInUseError} <= error_classes
    classes_without_base = {
        error_class for error_class in error_classes if not issubclass(error_class, ProcrastinateIterationError)
    }
    assert classes_without_base == set()


# An error whose copy fails would hide the first error, such as in a test runner with several processes.
@pytest.mark.side_case
@pytest.mark.parametrize(
    "error", [*TYPED_ERRORS, *PACKAGE_ERRORS, *INTERNAL_ERRORS], ids=lambda error: type(error).__name__
)
@pytest.mark.parametrize(
    "make_copy",
    [
        pytest.param(copy.deepcopy, id="deepcopy"),
        pytest.param(copy_through_pickle, id="pickle"),
    ],
)
def test_error_survives_copy(make_copy: Callable[[Exception], Exception], error: Exception):
    error_copy = make_copy(error)

    assert type(error_copy) is type(error)
    assert error_copy.args == error.args
    assert get_comparable_attributes(error_copy) == get_comparable_attributes(error)
    assert str(error_copy) == str(error)


# `asdict` copies the error, so a usage guard that stores its calls as dicts would fail.
@pytest.mark.side_case
def test_recorded_call_with_error_becomes_dict():
    error = RateLimitedError(scope=ThrottleScope.TENANT, retry_after=timedelta(seconds=90))
    recorded_call = RecordedCall(operation_code="crm.contacts_page", error=error)

    call_dict = dataclasses.asdict(recorded_call)

    error_copy = call_dict.pop("error")
    assert call_dict == {"operation_code": "crm.contacts_page", "has_unknown_result": False}
    assert type(error_copy) is type(error)
    assert vars(error_copy) == vars(error)
