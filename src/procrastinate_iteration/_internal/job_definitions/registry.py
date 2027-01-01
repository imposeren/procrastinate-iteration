"""The registry of job definitions, with the rules that a job definition keeps.

Docs: architecture/setup.md#the-registry-of-job-definitions
Docs: architecture/jobs/releases.md#the-base-models
"""

import dataclasses
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, TypeGuard, assert_never, get_args

from pydantic import BaseModel
from typing_extensions import is_typeddict

from procrastinate_iteration._internal.queues import DEFAULT_QUEUES, MAX_QUEUE_NAME_BYTES, SYSTEM_QUEUE
from procrastinate_iteration.definitions import InputModel, JobDefinition, JobKind, StateModel
from procrastinate_iteration.errors import SetupError
from procrastinate_iteration.settings import JobSchedulerSettings

from .job_iterations import find_job_iterations
from .model_classes import JobModelClasses
from .model_walk import FieldClassWalk, is_named_tuple

RequiredAttributeName = Literal["name", "kind", "state_version", "running_time_limit_seconds"]
"""The name of a class attribute that each job definition sets."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RegisteredJobDefinition:
    """A job definition that keeps the rules, with the models that its class names."""

    definition: JobDefinition[Any, Any]
    """The instance that serves every submitted job of the process."""

    input_model: type[InputModel]
    """The model of its input."""

    state_model: type[StateModel]
    """The model of its saved state."""

    @property
    def queue(self) -> str:
        """The queue of its submitted jobs: its own, or the default one of its kind."""
        return DEFAULT_QUEUES[self.definition.kind] if self.definition.queue is None else self.definition.queue


class JobDefinitionCheck:
    """The rules that a job definition keeps on its own, whatever else is registered."""

    NAMED_TUPLE_PROBLEM: ClassVar[str] = "is a named tuple, which refuses a value with one more field"

    REQUIRED_ATTRIBUTE_NAMES: ClassVar[tuple[RequiredAttributeName, ...]] = get_args(RequiredAttributeName)

    RESCUE_SECONDS: ClassVar[int] = 95
    """The time of one rescue after a killed worker, with the default settings."""

    def __init__(self, settings: JobSchedulerSettings) -> None:
        self.settings = settings

    def describe_problems(
        self, definition: JobDefinition[Any, Any], *, input_argument: object, state_argument: object
    ) -> list[str]:
        """Return each rule that the job definition breaks, with the type arguments that its class gives."""
        return [
            *self.describe_attribute_problems(definition),
            *self.describe_job_iteration_problems(type(definition)),
            *self.describe_input_problems(input_argument),
            *self.describe_state_problems(state_argument),
        ]

    def describe_attribute_problems(self, definition: JobDefinition[Any, Any]) -> list[str]:
        """Return what is wrong with the class attributes."""
        problems: list[str] = []
        for attribute_name in self.REQUIRED_ATTRIBUTE_NAMES:
            if not hasattr(definition, attribute_name):
                problems.append(f"`{attribute_name}` is not set")
                continue
            type_problem = self.describe_type_problem(attribute_name, getattr(definition, attribute_name))
            if type_problem is not None:
                problems.append(f"`{attribute_name}` {type_problem}")
        if getattr(definition, "kind", None) is JobKind.BATCH:
            problems.append("`kind` is `JobKind.BATCH`, which this release does not run")
        queue_problem = self.describe_queue_problem(definition.queue)
        if queue_problem is not None:
            problems.append(f"`queue` {queue_problem}")
        limit_seconds = getattr(definition, "running_time_limit_seconds", None)
        if self.is_int(limit_seconds):
            if limit_seconds < 1:
                problems.append("`running_time_limit_seconds` is below 1")
            # The longest wait counts from the submit and also ends a submitted job that a rescue made pending again. So
            # a worker that is killed just before the running time limit must leave time for the rescue.
            if limit_seconds + self.RESCUE_SECONDS >= self.settings.latency_sensitive_job_max_wait_seconds:
                problems.append(
                    f"`running_time_limit_seconds` plus {self.RESCUE_SECONDS} is not below"
                    " `latency_sensitive_job_max_wait_seconds`"
                )
        return problems

    @classmethod
    def describe_type_problem(cls, attribute_name: RequiredAttributeName, value: object) -> str | None:
        """Return why a required class attribute cannot have the value, or None when its type is right."""
        match attribute_name:
            case "name":
                return None if isinstance(value, str) and value else "is not a text of at least one character"
            case "kind":
                return None if isinstance(value, JobKind) else "is not a `JobKind`"
            case "state_version" | "running_time_limit_seconds":
                return None if cls.is_int(value) else "is not an `int`"
            case _:
                assert_never(attribute_name)

    @staticmethod
    def describe_queue_problem(queue: object) -> str | None:
        """Return why the class attribute `queue` cannot have the value, or None when it can."""
        if queue is None:
            return None
        if not isinstance(queue, str):
            return "is neither a text nor None"
        if queue == SYSTEM_QUEUE:
            return f"is `{SYSTEM_QUEUE}`, which is only for the package's own work"
        if len(queue.encode()) > MAX_QUEUE_NAME_BYTES:
            return f"is `{queue}`, which is longer than {MAX_QUEUE_NAME_BYTES} bytes in UTF-8"
        return None

    @staticmethod
    def is_int(value: object) -> TypeGuard[int]:
        """Return whether the value is an `int` and no `bool`, which Python counts as one."""
        return isinstance(value, int) and not isinstance(value, bool)

    @staticmethod
    def describe_job_iteration_problems(definition_class: type[JobDefinition[Any, Any]]) -> list[str]:
        """Return what is wrong with the methods that are marked as job iterations."""
        job_iterations = find_job_iterations(definition_class)
        if not job_iterations:
            return ["no method is marked with `job_iteration`"]

        problems: list[str] = []
        for method in job_iterations:
            if method.idempotent is None:
                problems.append(
                    f"`{method.name}` overrides a job iteration and is not marked with `job_iteration` itself"
                )
            elif not method.idempotent:
                problems.append(f"`{method.name}` is marked `idempotent=False`, which this release does not run")
        if len(job_iterations) > 1 and definition_class.pick_iteration is JobDefinition.pick_iteration:
            names = ", ".join(f"`{method.name}`" for method in job_iterations)
            problems.append(f"it has several job iterations ({names}) and does not override `pick_iteration`")
        return problems

    @classmethod
    def describe_input_problems(cls, input_argument: object) -> list[str]:
        """Return what is wrong with the first type argument of `JobDefinition`."""
        if not isinstance(input_argument, type):
            return ["the type argument for the input is not a class"]
        if not issubclass(input_argument, InputModel):
            return [f"the input `{input_argument.__qualname__}` is not built on `InputModel`"]
        problems: list[str] = []
        try:
            for field_class in FieldClassWalk.iterate_classes(input_argument):
                problem = cls.describe_input_class_problem(field_class)
                if problem is not None:
                    problems.append(f"`{field_class.__qualname__}` in the input {problem}")
        except NameError as error:
            problems.append(f"an annotation in the input cannot be resolved ({error})")
        return problems

    @classmethod
    def describe_input_class_problem(cls, field_class: type) -> str | None:
        """Return why the class refuses a stored input with an unknown field, or None when it takes one."""
        if is_named_tuple(field_class):
            return cls.NAMED_TUPLE_PROBLEM
        if cls.get_extra(field_class) == "forbid":
            return "forbids unknown fields"
        return None

    @classmethod
    def describe_state_problems(cls, state_argument: object) -> list[str]:
        """Return what is wrong with the second type argument of `JobDefinition`."""
        if not isinstance(state_argument, type):
            return ["the type argument for the state is not a class"]
        if not issubclass(state_argument, BaseModel):
            return [f"the state `{state_argument.__qualname__}` is not built on `StateModel`"]
        problems: list[str] = []
        try:
            for field_class in FieldClassWalk.iterate_classes(state_argument):
                problem = cls.describe_state_class_problem(field_class)
                if problem is not None:
                    problems.append(f"`{field_class.__qualname__}` in the state {problem}")
        except NameError as error:
            problems.append(f"an annotation in the state cannot be resolved ({error})")
        return problems

    @classmethod
    def describe_state_class_problem(cls, field_class: type) -> str | None:
        """Return why the class may lose or refuse an unknown field of a saved state, or None when it keeps each one."""
        if issubclass(field_class, BaseModel):
            if not issubclass(field_class, StateModel):
                return "is not built on `StateModel`"
            if cls.get_extra(field_class) != "allow":
                return 'does not keep unknown fields, since its `extra` is not `"allow"`'
        elif dataclasses.is_dataclass(field_class):
            return "is a dataclass, which does not keep unknown fields"
        elif is_typeddict(field_class):
            return "is a `TypedDict`, which does not keep unknown fields"
        elif is_named_tuple(field_class):
            return cls.NAMED_TUPLE_PROBLEM
        return None

    @staticmethod
    def get_extra(field_class: type) -> object:
        """Return the `extra` of the class's Pydantic configuration, or None when it sets none."""
        if issubclass(field_class, BaseModel):
            return field_class.model_config.get("extra")
        # Where Pydantic keeps the configuration of its dataclasses, and reads the one of a `TypedDict`
        return getattr(field_class, "__pydantic_config__", {}).get("extra")


class JobDefinitionRegistry:
    """The job definitions of one job scheduler."""

    def __init__(self, settings: JobSchedulerSettings) -> None:
        """Make an empty registry.

        Args:
            settings: The settings that a job definition's queue and running time limit are compared with.
        """
        self.settings = settings
        self.definitions_by_name: dict[str, RegisteredJobDefinition] = {}
        self.definitions_by_class: dict[type[JobDefinition[Any, Any]], RegisteredJobDefinition] = {}
        self.is_closed = False

    def register(self, definition: JobDefinition[Any, Any]) -> None:
        """Add a job definition.

        Args:
            definition: The instance that serves every submitted job of this job definition in the process.

        Raises:
            SetupError: The registry is closed, or the job definition breaks rules, all of which the text names.
        """
        definition_class = type(definition)
        if self.is_closed:
            raise self.make_refusal(definition_class, ["the job scheduler was entered already"])

        input_argument, state_argument = JobModelClasses.get_model_classes(definition_class)
        problems = [
            *self.describe_collision_problems(definition),
            *JobDefinitionCheck(self.settings).describe_problems(
                definition, input_argument=input_argument, state_argument=state_argument
            ),
        ]
        if problems:
            raise self.make_refusal(definition_class, problems)

        registered_definition = RegisteredJobDefinition(
            definition=definition, input_model=input_argument, state_model=state_argument
        )
        self.definitions_by_name[definition.name] = registered_definition
        self.definitions_by_class[definition_class] = registered_definition

    def close(self) -> None:
        """Refuse every later `register`, since the job scheduler is entered."""
        self.is_closed = True

    def check_queues(self) -> None:
        """Check that the queue of each job definition is served.

        Raises:
            SetupError: A queue is not among the served queues. The text names every such job definition.
        """
        problems = [
            f"the queue `{registered_definition.queue}` of `{definition_class.__qualname__}` is not in `served_queues`"
            for definition_class, registered_definition in self.definitions_by_class.items()
            if registered_definition.queue not in self.settings.served_queues
        ]
        if problems:
            raise SetupError("The job scheduler cannot be entered", details="; ".join(problems))

    def find_by_class(self, definition_class: type[JobDefinition[Any, Any]]) -> RegisteredJobDefinition | None:
        """Return the job definition of a class.

        Args:
            definition_class: The class of the registered instance. A base class of it does not count.

        Returns:
            The job definition, or None when it is not registered.
        """
        return self.definitions_by_class.get(definition_class)

    def find_by_name(self, name: str) -> RegisteredJobDefinition | None:
        """Return the job definition with a registered name.

        Args:
            name: The name, such as from a job record.

        Returns:
            The job definition, or None when this process does not know the name.
        """
        return self.definitions_by_name.get(name)

    def describe_collision_problems(self, definition: JobDefinition[Any, Any]) -> list[str]:
        """Return a problem when the class or the name is registered already."""
        if type(definition) in self.definitions_by_class:
            return ["its class is registered already"]
        name = getattr(definition, "name", None)
        namesake = self.definitions_by_name.get(name) if isinstance(name, str) else None
        if namesake is None:
            return []
        return [f"its name `{name}` is registered already, by `{type(namesake.definition).__qualname__}`"]

    @staticmethod
    def make_refusal(definition_class: type, problems: list[str]) -> SetupError:
        """Make the error that names the job definition's class and each problem."""
        return SetupError(
            "The job definition is refused", details=f"`{definition_class.__qualname__}`: {'; '.join(problems)}"
        )
