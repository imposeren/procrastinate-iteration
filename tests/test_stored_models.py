"""Tests of the stored form of inputs, saved states and the details of an ending.

Docs: architecture/jobs/releases.md#the-base-models
Docs: architecture/jobs/observability.md#the-end-cause
"""

import traceback
from datetime import date
from typing import Annotated, Any, Literal

import pytest
from pydantic import ConfigDict, Field, ValidationError

from procrastinate_iteration._internal.storage.stored_models import (
    ModelRefusalError,
    dump_details,
    dump_model,
    hide_refused_values,
    restore_model,
)
from procrastinate_iteration.definitions import StateModel
from procrastinate_iteration.errors import SetupError


class StrictState(StateModel):
    model_config = ConfigDict(strict=True)

    earliest_change_date: date
    page_sizes: tuple[int, ...]


class RenamedState(StateModel):
    next_page: int = Field(validation_alias="nextPage", serialization_alias="nextPage")


class LooseState(StateModel):
    value: object = None
    ratio: float = 0


class PageCursor(StateModel):
    kind: Literal["page"] = "page"


class TokenCursor(StateModel):
    kind: Literal["token"] = "token"
    token: int


class PersonalState(StateModel):
    """A state with values that Pydantic puts into its errors: the keys of a dict, and the tag of a union."""

    imported_counts: dict[str, int] = Field(default_factory=dict[str, int])
    cursor: Annotated[PageCursor | TokenCursor, Field(discriminator="kind")] = PageCursor()


def make_nested_list(depth: int) -> list[Any]:
    """Make a list in a list, and so on."""
    nested_list: list[Any] = []
    for _ in range(depth):
        nested_list = [nested_list]
    return nested_list


# ---- Main cases ----


@pytest.mark.main_case
def test_strict_model_reads_its_own_stored_form():
    state = StrictState(earliest_change_date=date(2026, 12, 30), page_sizes=(50, 100))

    stored_values = dump_model(state)
    restored_state = restore_model(StrictState, stored_values)

    assert stored_values == {"earliest_change_date": "2026-12-30", "page_sizes": [50, 100]}
    assert restored_state == state


@pytest.mark.main_case
def test_field_is_stored_under_its_alias():
    stored_values = dump_model(RenamedState.model_validate({"nextPage": 2}))
    restored_state = restore_model(RenamedState, stored_values)

    assert stored_values == {"nextPage": 2}
    assert restored_state.next_page == 2


@pytest.mark.main_case
def test_value_of_wrong_type_is_refused_on_way_back():
    # `model_copy` checks nothing, and Pydantic warns of such a value when it dumps it.
    stored_values = dump_model(LooseState().model_copy(update={"ratio": "half"}))

    with pytest.raises(ValidationError) as error_info:
        restore_model(LooseState, stored_values)

    assert [error["loc"] for error in error_info.value.errors()] == [("ratio",)]
    assert "half" not in str(error_info.value)


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("stored_values", "problems_text"),
    [
        pytest.param(
            {"imported_counts": {"ann@example.com": "many", "bob@example.com": "few"}},
            "`imported_counts`: int_parsing",
            id="keys-of-dict",
        ),
        pytest.param({"cursor": {"kind": "ann@example.com"}}, "`cursor`: union_tag_invalid", id="unknown-tag"),
        pytest.param(
            {"imported_counts": 1, "cursor": {"kind": "token"}},
            "`imported_counts`: dict_type, `cursor`: missing",
            id="two-fields",
        ),
    ],
)
def test_refusal_names_only_fields_and_kinds_of_problems(stored_values: dict[str, object], problems_text: str):
    with pytest.raises(ModelRefusalError) as error_info, hide_refused_values():
        restore_model(PersonalState, stored_values)

    assert str(error_info.value) == (
        "A model refuses its values, or holds one that has no form in JSON (model: `PersonalState`, problems:"
        f" {problems_text})"
    )
    traceback_text = "".join(traceback.format_exception(error_info.value))
    assert "ann@example.com" not in traceback_text
    assert "ValidationError" not in traceback_text


@pytest.mark.main_case
def test_details_are_stored_as_json_values():
    details = {"skipped": ["a", 1, None], "pages": (1, 2), "": {"nested": True}}

    stored_details = dump_details(details)

    assert stored_details == {"skipped": ["a", 1, None], "pages": [1, 2], "": {"nested": True}}


# ---- Side cases ----


@pytest.mark.side_case
@pytest.mark.parametrize(
    "state",
    [
        pytest.param(LooseState(ratio=float("nan")), id="number-outside-json"),
        pytest.param(LooseState(value=object()), id="object-of-unknown-class"),
    ],
)
def test_value_without_form_in_json_is_refused(state: LooseState):
    with pytest.raises(ValidationError) as error_info:
        dump_model(state)

    assert str(error_info.value) == (
        "1 validation error for LooseState\n  The model holds a value that has no form in JSON [type=not_json]"
    )


@pytest.mark.side_case
def test_refusal_of_whole_model_names_no_field():
    with pytest.raises(ModelRefusalError) as error_info, hide_refused_values():
        dump_model(LooseState(ratio=float("nan")))

    assert str(error_info.value) == (
        "A model refuses its values, or holds one that has no form in JSON (model: `LooseState`, problems: not_json)"
    )


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("details", "key_text"),
    [
        pytest.param({"ok": 1, "contact": object()}, "'contact'", id="unknown-class"),
        pytest.param({"share": float("nan")}, "'share'", id="nan"),
        pytest.param({"pages": [{1: "a"}]}, "'pages'", id="nested-key-without-text"),
        pytest.param({"tree": make_nested_list(depth=100_000)}, "'tree'", id="nested-too-deeply"),
        pytest.param({7: "a"}, "7", id="top-level-key-without-text"),
    ],
)
def test_details_without_form_in_json_are_refused(details: Any, key_text: str):
    with pytest.raises(SetupError) as error_info:
        dump_details(details)
    assert str(error_info.value) == (
        f"The details of `Finish` hold something that has no form in JSON (under the key {key_text})"
    )
    # A chained error can show a nested key in its notes.
    assert (error_info.value.__cause__, error_info.value.__context__) == (None, None)
