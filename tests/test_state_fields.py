"""Tests of the checks of a saved state's unknown fields.

Docs: architecture/jobs/releases.md#changing-a-saved-state
"""

import pytest

from procrastinate_iteration._internal.storage.state_fields import check_no_unknown_fields
from procrastinate_iteration.definitions import StateModel
from procrastinate_iteration.errors import SavedStateFieldError
from procrastinate_iteration.testing import check_next_state


class Cursor(StateModel):
    token: str = ""


class NotesCursor(Cursor):
    pass


class Position(StateModel):
    cursor: Cursor = Cursor()


class ImportState(StateModel):
    position: Position = Position()
    cursor: Cursor | None = None
    page_cursors: list[Cursor] | None = None
    cursor_by_email: dict[str, Cursor] | None = None
    imported_count: int = 0


class NotesImportState(ImportState):
    pass


# ---- Main cases ----


@pytest.mark.main_case
def test_changed_copy_of_state_keeps_unknown_fields():
    state = ImportState.model_validate({"added_later": 1, "cursor": {"token": "a", "added_in_cursor": 2}})
    assert state.cursor is not None

    next_state = state.model_copy(update={"cursor": state.cursor.model_copy(update={"token": "b"})})

    check_next_state(state, next_state)


@pytest.mark.main_case
def test_misspelled_field_in_next_state_is_refused():
    state = ImportState()

    with pytest.raises(SavedStateFieldError) as error_info:
        check_next_state(state, state.model_copy(update={"importd_count": 1}))

    assert error_info.value.field_path == "importd_count"


@pytest.mark.main_case
def test_state_built_anew_without_unknown_field_is_refused():
    with pytest.raises(SavedStateFieldError) as error_info:
        check_next_state(ImportState.model_validate({"added_later": 1}), ImportState(imported_count=1))

    assert error_info.value.field_path == "added_later"


@pytest.mark.main_case
def test_difference_in_model_below_state_is_refused_with_its_path():
    state_before = ImportState()
    state_after = ImportState.model_validate({"position": {"cursor": {"tokn": "b"}}})

    with pytest.raises(SavedStateFieldError) as error_info:
        check_next_state(state_before, state_after)

    assert error_info.value.field_path == "position.cursor.tokn"
    assert str(error_info.value) == (
        "The saved state holds an unknown field that it may not hold, or lacks one that it has to keep (field:"
        " `position.cursor.tokn`)"
    )


@pytest.mark.main_case
def test_first_state_without_unknown_field_is_allowed():
    check_no_unknown_fields(ImportState(cursor=Cursor(token="a"), page_cursors=[Cursor()]))


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("stored_state", "field_path"),
    [
        pytest.param({"cursor": {"tokn": "a"}}, "cursor.tokn", id="in-field"),
        pytest.param({"page_cursors": [{}, {"tokn": "a"}]}, "page_cursors.tokn", id="in-list"),
        pytest.param({"cursor_by_email": {"ann@example.com": {"tokn": "a"}}}, "cursor_by_email.tokn", id="in-dict"),
    ],
)
def test_unknown_field_in_first_state_is_refused(stored_state: dict[str, object], field_path: str):
    first_state = ImportState.model_validate(stored_state)

    with pytest.raises(SavedStateFieldError) as error_info:
        check_no_unknown_fields(first_state)

    assert error_info.value.field_path == field_path


# ---- Side cases ----


@pytest.mark.side_case
def test_changed_value_of_unknown_field_is_allowed():
    check_next_state(ImportState.model_validate({"added_later": 1}), ImportState.model_validate({"added_later": 2}))


# A job iteration that changes to another kind of model would otherwise fail.
@pytest.mark.side_case
@pytest.mark.parametrize(
    "next_state",
    [
        pytest.param(ImportState(cursor=NotesCursor()), id="in-field"),
        pytest.param(NotesImportState(cursor=Cursor()), id="states"),
    ],
)
def test_fields_of_models_of_different_classes_are_not_compared(next_state: ImportState):
    check_next_state(ImportState(cursor=Cursor.model_validate({"added_later": 1})), next_state)


# A job iteration that replaces the items of a list would otherwise fail.
@pytest.mark.side_case
def test_models_in_list_and_dict_are_not_compared():
    cursor = Cursor.model_validate({"added_later": 1})

    check_next_state(
        ImportState(page_cursors=[cursor], cursor_by_email={"ann@example.com": cursor}),
        ImportState(page_cursors=[Cursor()], cursor_by_email={"ann@example.com": Cursor()}),
    )
