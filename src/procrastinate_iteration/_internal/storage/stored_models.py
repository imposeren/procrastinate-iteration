"""The stored form of an input, a saved state or the details of an ending: the JSON values of a job record.

Docs: architecture/jobs/job-record.md#what-it-holds
Docs: architecture/jobs/releases.md#the-base-models
Docs: architecture/jobs/observability.md#the-end-cause
"""

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import TypeVar

from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticCustomError
from typing_extensions import override

from procrastinate_iteration.errors import JobSchedulerError, SetupError

ModelT = TypeVar("ModelT", bound=BaseModel)


class ModelRefusalError(JobSchedulerError):
    """The model of an input or a state refuses its values, or holds a value that has no form in JSON.

    It stands in a log line in place of a `pydantic.ValidationError`, whose text can hold values: the keys of a dict and
    the tag of a discriminated union.
    """

    model_name: str
    """See `__init__`."""

    problems: tuple[str, ...]
    """See `__init__`."""

    def __init__(self, *, model_name: str, problems: tuple[str, ...]) -> None:
        """Make the error, whose text holds both arguments and no value of the model.

        Args:
            model_name: The name of the model's class.
            problems: Each kind of problem once, as Pydantic's error type, behind the name of the model's field. One
                that concerns the whole model has the type only.
        """
        super().__init__("A model refuses its values, or holds one that has no form in JSON")
        self.model_name = model_name
        self.problems = problems

    @override
    def __str__(self) -> str:
        """Return the message with the model and the problems."""
        return f"{super().__str__()} (model: `{self.model_name}`, problems: {', '.join(self.problems)})"


@contextmanager
def hide_refused_values() -> Iterator[None]:
    """Replace a `pydantic.ValidationError` that leaves the block by an error that a log line may show.

    Wrap only the package's own reading and writing of a model, and no other code of the host app.

    Yields:
        Nothing.

    Raises:
        ModelRefusalError: A model refused its values, or held one that has no form in JSON.
    """
    try:
        yield
    except ValidationError as error:
        # `loc` is the path to the refused value. It begins with the name or the alias of the model's field. Keys and
        # indexes follow, which can be values of the host app. It is empty for a problem of the whole model. Several
        # items of one field often have the same problem.
        problems = dict.fromkeys(
            f"`{details['loc'][0]}`: {details['type']}" if details["loc"] else details["type"]
            for details in error.errors(include_url=False, include_context=False, include_input=False)
        )
        raise ModelRefusalError(model_name=error.title, problems=tuple(problems)) from None


def dump_model(model: BaseModel) -> dict[str, object]:
    """Turn a model into its stored form.

    A value of a wrong type, such as after `model_copy`, may pass here. `restore_model` refuses it and names the field,
    so Pydantic's warnings about it are left out.

    Args:
        model: The input or the state.

    Returns:
        The JSON values, by the names under which the fields are written.

    Raises:
        pydantic.ValidationError: A value has no form in JSON, such as a NaN or an object of an unknown class.
    """
    try:
        stored_values = model.model_dump(mode="json", by_alias=True, warnings=False)
        # Pydantic leaves a NaN and an infinity as they are, and PostgreSQL refuses them.
        json.dumps(stored_values, allow_nan=False)
    except ValueError as error:
        raise ValidationError.from_exception_data(
            type(model).__name__,
            [
                {
                    "type": PydanticCustomError("not_json", "The model holds a value that has no form in JSON"),
                    "input": model,
                }
            ],
            hide_input=True,
        ) from error
    return stored_values


def restore_model(model_class: type[ModelT], stored_values: Mapping[str, object]) -> ModelT:
    """Make a model from its stored form.

    Args:
        model_class: The model of the input or of the state.
        stored_values: The JSON values, as `dump_model` gave them or as a job record holds them.

    Returns:
        The model.

    Raises:
        pydantic.ValidationError: The model refuses the values.
    """
    # Read as JSON, since a strict model refuses a date as a text or a tuple as a list when it gets Python values
    return model_class.model_validate_json(json.dumps(stored_values))


def dump_details(details: Mapping[str, object]) -> dict[str, object]:
    """Turn the details of an ending into their stored form.

    Args:
        details: The details that the job definition gave.

    Returns:
        The JSON values, which later changes to `details` do not reach.

    Raises:
        SetupError: A key at any depth is no text, or a value has no form in JSON. The text names the top-level key and
            leaves the value out. No error is chained to it, since the notes of that one can hold a nested key.
    """
    stored_details: dict[str, object] = {}
    for key, value in details.items():
        try:
            stored_details[key] = json.loads(json.dumps(value, allow_nan=False))
            # `json.dumps` turns a number as a key into a text.
            has_json_form = isinstance(key, str) and not has_non_text_key(value)
        except (TypeError, ValueError, RecursionError):
            has_json_form = False
        if not has_json_form:
            raise SetupError(
                "The details of `Finish` hold something that has no form in JSON", details=f"under the key {key!r}"
            )
    return stored_details


def has_non_text_key(value: object) -> bool:
    """Return whether a dict in the value, at any depth, has a key that is no text."""
    if isinstance(value, dict):
        return any(not isinstance(key, str) or has_non_text_key(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(has_non_text_key(item) for item in value)
    return False
