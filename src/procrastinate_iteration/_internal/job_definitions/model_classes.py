"""Finding the models of a job definition in the type arguments of its class.

Docs: architecture/setup.md#the-registry-of-job-definitions
"""

from collections.abc import Mapping
from typing import Any, TypeVar, get_args, get_origin

from pydantic import BaseModel
from typing_extensions import get_original_bases

from procrastinate_iteration.definitions import JobDefinition


class JobModelClasses:
    """The models that the class of a job definition names: the one of the input, and the one of the saved state."""

    @classmethod
    def get_model_classes(cls, definition_class: type[JobDefinition[Any, Any]]) -> tuple[Any, Any]:
        """Return the models that a class gives as the type arguments of `JobDefinition`, without a check of them.

        Args:
            definition_class: The class of a job definition.

        Returns:
            The model of the input and the model of the saved state. Of a class that breaks the rules of a job
            definition, each may be anything.
        """
        return cls.resolve_type_arguments(definition_class, {})

    @classmethod
    def resolve_type_arguments(
        cls, definition_class: type[JobDefinition[Any, Any]], known_arguments: Mapping[object, Any]
    ) -> tuple[Any, Any]:
        """Return the two type arguments of `JobDefinition` that the class or a base class of it gives.

        With several bases that are built on `JobDefinition`, the first one that gives two classes counts, so a mixin
        without type arguments may come first. An argument that no class gives is returned as its type variable.

        Args:
            definition_class: `JobDefinition` or a class built on it.
            known_arguments: The type argument of each type variable of the class, as a subclass gives it.
        """
        if definition_class is JobDefinition:
            # In the order of `JobDefinition.__parameters__`: the input, then the state
            input_argument, state_argument = known_arguments.values()
            return input_argument, state_argument

        argument_pairs: list[tuple[Any, Any]] = []
        for base in get_original_bases(definition_class):
            base_class = get_origin(base) or base
            if not issubclass(base_class, JobDefinition):
                continue
            parameters = base_class.__parameters__
            base_arguments = {
                parameter: cls.substitute_type_variables(argument, known_arguments)
                for parameter, argument in zip(parameters, get_args(base) or parameters, strict=True)
            }
            argument_pair = cls.resolve_type_arguments(base_class, base_arguments)
            if all(isinstance(argument, type) for argument in argument_pair):
                return argument_pair
            argument_pairs.append(argument_pair)
        return argument_pairs[0]

    @staticmethod
    def substitute_type_variables(argument: Any, known_arguments: Mapping[object, Any]) -> Any:
        """Return a type argument with the known type variables in it replaced, also those of a generic model."""
        if isinstance(argument, TypeVar):
            return known_arguments.get(argument, argument)
        if isinstance(argument, type) and issubclass(argument, BaseModel):
            generic_model: Any = argument
            parameters = generic_model.__pydantic_generic_metadata__["parameters"]
            if any(parameter in known_arguments for parameter in parameters):
                return generic_model[tuple(known_arguments.get(parameter, parameter) for parameter in parameters)]
        return argument
