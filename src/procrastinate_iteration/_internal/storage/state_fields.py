"""The unknown fields of a saved state: they stay from one state to the next, and a first state has none.

Docs: architecture/jobs/releases.md#changing-a-saved-state
"""

from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from typing import ClassVar, TypeVar, assert_never

from pydantic import AliasChoices, AliasPath, BaseModel
from pydantic.fields import FieldInfo

from procrastinate_iteration._internal.job_definitions.model_walk import FieldClassWalk
from procrastinate_iteration.errors import SavedStateFieldError

StateT = TypeVar("StateT", bound=BaseModel)


def check_unknown_fields_kept(state_before: BaseModel, state_after: BaseModel) -> None:
    """Check that two states hold unknown fields of the same names, also in the models that their fields hold directly.

    Two models of different classes below the states are not compared, nor is a model inside a list or a dict.

    Args:
        state_before: The state that the loop handed over to the job iteration.
        state_after: The state that the job iteration returned.

    Raises:
        SavedStateFieldError: An unknown field was added or dropped. It names the first one.
    """
    compare_unknown_fields(state_before, state_after, path_prefix="")


def check_no_unknown_fields(first_state: BaseModel) -> None:
    """Check that a first state holds no unknown field, nor does any model inside it, in a list or a dict too.

    Args:
        first_state: The state that the job definition made for a new submitted job.

    Raises:
        SavedStateFieldError: The state holds an unknown field. It names the first one.
    """
    for field_path in iterate_unknown_field_paths(first_state):
        raise SavedStateFieldError(field_path=field_path)


def check_all_unknown_fields_kept(state_before: BaseModel, state_after: BaseModel) -> None:
    """Check that a state still holds each unknown field that it held before a save, also inside a list or a dict.

    Args:
        state_before: The state before the save.
        state_after: The state as it is read back.

    Raises:
        SavedStateFieldError: An unknown field is gone. It names the first one.
    """
    # Counted, since the models in a list or a dict share one path, and one of them may lose the field while another
    # keeps it
    lost_paths = Counter(iterate_unknown_field_paths(state_before)) - Counter(iterate_unknown_field_paths(state_after))
    for field_path in lost_paths:
        raise SavedStateFieldError(field_path=field_path)


def compare_unknown_fields(model_before: BaseModel, model_after: BaseModel, *, path_prefix: str) -> None:
    """Compare two models and, when they are of one class, the models that their fields hold."""
    changed_names = get_unknown_names(model_before) ^ get_unknown_names(model_after)
    if changed_names:
        raise SavedStateFieldError(field_path=path_prefix + min(changed_names))
    if type(model_before) is not type(model_after):
        return
    for name in type(model_before).model_fields:
        value_before = getattr(model_before, name)
        value_after = getattr(model_after, name)
        if isinstance(value_before, BaseModel) and type(value_before) is type(value_after):
            compare_unknown_fields(value_before, value_after, path_prefix=f"{path_prefix}{name}.")


def iterate_unknown_field_paths(value: object) -> Iterator[str]:
    """Yield the path of each unknown field in a value."""
    for field_path_prefix, model in iterate_models(value, path_prefix=""):
        for name in sorted(get_unknown_names(model)):
            yield field_path_prefix + name


def iterate_models(value: object, *, path_prefix: str) -> Iterator[tuple[str, BaseModel]]:
    """Yield each model in a value, with the start of the paths of its fields.

    A path has no index of a list and no key of a dict, since a key is a value of the state and may be personal.
    """
    if isinstance(value, BaseModel):
        yield path_prefix, value
        for name in type(value).model_fields:
            yield from iterate_models(getattr(value, name), path_prefix=f"{path_prefix}{name}.")
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from iterate_models(item, path_prefix=path_prefix)
    elif isinstance(value, Collection) and not isinstance(value, str | bytes):
        for item in value:
            yield from iterate_models(item, path_prefix=path_prefix)


def get_unknown_names(model: BaseModel) -> set[str]:
    """Return the names of the fields that the model's class does not know."""
    return set(model.model_extra or ())


class NewerRelease:
    """What a newer release could have written into a saved state, for the check of a stored example."""

    ADDED_FIELD_NAME: ClassVar[str] = "field_of_newer_release"

    @classmethod
    def add_unknown_fields(cls, state: StateT) -> StateT:
        """Copy a state and add an unknown field to each model in it, at any depth, also in a list or a dict.

        Its name is one that no model of the state uses and that no unknown field there has.

        Args:
            state: The state.

        Returns:
            The copy, as a newer release could have written it.

        Raises:
            SavedStateFieldError: A model has no place for unknown fields. The error names the added one.
        """
        # Down to the last model, since one that comes from the default of a field belongs to the class
        changed_state = state.model_copy(deep=True)
        models = list(iterate_models(changed_state, path_prefix=""))
        used_names: set[str] = set()
        for model_class in FieldClassWalk.iterate_classes(type(state)):
            used_names |= cls.get_known_names(model_class)
        for _, model in models:
            used_names |= get_unknown_names(model)
        added_name = cls.ADDED_FIELD_NAME
        while added_name in used_names:
            added_name += "_"
        for field_path_prefix, model in models:
            if model.model_extra is None:
                raise SavedStateFieldError(field_path=field_path_prefix + added_name)
            # The models are frozen, and this dict is not.
            model.model_extra[added_name] = "kept"
        return changed_state

    @classmethod
    def get_known_names(cls, field_class: type) -> set[str]:
        """Return the names of a model's fields, and those under which they are read and written."""
        if not issubclass(field_class, BaseModel):
            return set()
        known_names: set[str | None] = set()
        for name, field in field_class.model_fields.items():
            known_names |= {name, field.alias, field.serialization_alias, *cls.get_validation_alias_names(field)}
        return {name for name in known_names if name is not None}

    @staticmethod
    def get_validation_alias_names(field: FieldInfo) -> set[str]:
        """Return the names under which a field's `validation_alias` finds its value, the outermost one of a path."""
        match field.validation_alias:
            case None:
                return set()
            case str() as alias:
                return {alias}
            case AliasPath() as path:
                return {str(path.path[0])}
            case AliasChoices() as choices:
                return {choice if isinstance(choice, str) else str(choice.path[0]) for choice in choices.choices}
            case _:
                assert_never(field.validation_alias)
