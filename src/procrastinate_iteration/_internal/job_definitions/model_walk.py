"""Finding every class with fields that a Pydantic model holds, at any depth.

Docs: architecture/jobs/releases.md#the-base-models
"""

import dataclasses
from collections.abc import Iterator
from typing import Annotated, Any, NewType, TypeVar, get_args, get_origin, get_type_hints

from pydantic import BaseModel
from typing_extensions import is_typeddict


class FieldClassWalk:
    """The walk through the fields of a Pydantic model, down to every class with fields of its own."""

    @classmethod
    def iterate_classes(cls, model: type[BaseModel]) -> Iterator[type]:
        """Yield the given model, then every class with fields that it holds at any depth.

        A class with fields is a model, a dataclass, a `TypedDict` or a named tuple. Each one is yielded once.

        The walk looks inside lists, dicts, tuples, unions, `Annotated`, type aliases and `NewType`, and ends for a
        model that holds itself. For a type variable that a generic class leaves open, it looks at the bound or the
        constraints.

        Args:
            model: The model of an input or of a saved state.

        Yields:
            The classes.

        Raises:
            NameError: An annotation names a class that cannot be found. Pydantic's own error for it is a `NameError`
                too.
        """
        yielded_classes: set[type] = set()
        # Each declaration with whether it got type arguments, since its type variables are open only without them
        walked_declarations: set[tuple[object, bool]] = set()
        # Each annotation with whether the type variables in it are open
        remaining_annotations: list[tuple[object, bool]] = [(model, True)]
        while remaining_annotations:
            annotation, has_open_variables = remaining_annotations.pop()
            if isinstance(annotation, TypeVar):
                if has_open_variables:
                    possible_types = annotation.__constraints__ or (annotation.__bound__,)
                    remaining_annotations.extend((possible_type, True) for possible_type in possible_types)
                continue
            if isinstance(annotation, NewType):
                remaining_annotations.append((annotation.__supertype__, has_open_variables))
                continue

            origin = get_origin(annotation)
            arguments = get_args(annotation)
            if origin is Annotated:
                # What follows the type is metadata.
                arguments = arguments[:1]
            remaining_annotations.extend((argument, has_open_variables) for argument in arguments)

            # A generic dataclass or type alias with arguments has its fields or its value at the origin.
            declaration: Any = annotation if origin is None else origin
            is_field_class = isinstance(declaration, type) and cls.has_fields(declaration)
            if not is_field_class and not hasattr(declaration, "__value__"):
                continue
            walked_declaration = (declaration, origin is not None)
            if walked_declaration in walked_declarations:
                continue
            walked_declarations.add(walked_declaration)
            if is_field_class and declaration not in yielded_classes:
                yielded_classes.add(declaration)
                yield declaration
            remaining_annotations.extend(
                (inner_annotation, origin is None) for inner_annotation in cls.resolve_inner_annotations(declaration)
            )

    @staticmethod
    def has_fields(candidate: type) -> bool:
        """Return whether the class is a model, a dataclass, a `TypedDict` or a named tuple."""
        return (
            issubclass(candidate, BaseModel)
            or dataclasses.is_dataclass(candidate)
            or is_typeddict(candidate)
            or is_named_tuple(candidate)
        )

    @staticmethod
    def resolve_inner_annotations(declaration: Any) -> list[object]:
        """Return the value of a type alias, or the annotations of the fields of a class.

        It completes a model.
        """
        if hasattr(declaration, "__value__"):
            return [declaration.__value__]
        if issubclass(declaration, BaseModel):
            # A model that names a later class gets its annotations resolved only here. It does nothing for a complete
            # one.
            declaration.model_rebuild()
            return [field.annotation for field in declaration.model_fields.values()]
        return list(get_type_hints(declaration, include_extras=True).values())


def is_named_tuple(candidate: type) -> bool:
    """Return whether the class is a named tuple.

    Args:
        candidate: Any class.

    Returns:
        True for a class made with `typing.NamedTuple` or `collections.namedtuple`.
    """
    return issubclass(candidate, tuple) and hasattr(candidate, "_fields")
