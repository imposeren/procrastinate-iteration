"""Tests of the registry of job definitions, through `JobScheduler.register` where that is enough.

Docs: architecture/setup.md#the-registry-of-job-definitions
Docs: architecture/jobs/releases.md#the-base-models
"""

import dataclasses
from typing import Annotated, Any, ClassVar, Generic, NamedTuple, NewType, TypeVar
from unittest.mock import Mock

import pytest
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy.ext.asyncio import create_async_engine
from typing_extensions import TypeAliasType, TypedDict, override

from procrastinate_iteration._internal.job_definitions.registry import JobDefinitionRegistry
from procrastinate_iteration.definitions import (
    Finish,
    InputModel,
    InputT,
    JobDefinition,
    JobIterationContext,
    JobKind,
    ResourceUses,
    StateModel,
    StateT,
    job_iteration,
)
from procrastinate_iteration.errors import SetupError
from procrastinate_iteration.scheduler import JobScheduler
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.testing import AlwaysGoUsageGuard

# Type variables of the generic models
AnyModelT = TypeVar("AnyModelT", bound=BaseModel)
ItemT = TypeVar("ItemT", bound=StateModel)

ListOfModels = TypeAliasType("ListOfModels", list[AnyModelT], type_params=(AnyModelT,))


MAX_WAIT_SECONDS = 200
"""A value for `latency_sensitive_job_max_wait_seconds`."""

HIGHEST_LIMIT_SECONDS = 104
"""The highest running time limit below `MAX_WAIT_SECONDS` that leaves the 95 seconds of one rescue."""


class ImportInput(InputModel):
    account_id: str = ""


class ImportState(StateModel):
    imported_count: int = 0


class JobDefinitionBase(JobDefinition[InputT, StateT]):
    """A host app's own base class, with everything but the class attributes that a job definition needs."""

    def get_target(self, job_input: InputT) -> str:
        return ""

    def get_resources(self, tenant: str, job_input: InputT) -> ResourceUses:
        return ResourceUses()

    def make_first_state(self, job_input: InputT) -> StateT:
        raise NotImplementedError

    @job_iteration(idempotent=True)
    async def import_page(self, state: StateT, context: JobIterationContext[InputT]) -> Finish[StateT]:
        return Finish(state)


class ImportContacts(JobDefinitionBase[ImportInput, ImportState]):
    name = "import-contacts"
    kind = JobKind.LATENCY_SENSITIVE
    state_version = 1
    running_time_limit_seconds = 300


class PagedState(StateModel, Generic[ItemT]):
    items: list[ItemT]


class PagedJobDefinitionBase(JobDefinitionBase[ImportInput, PagedState[ItemT]], Generic[ItemT]):
    pass


class ImportInTwoSteps(ImportContacts):
    @job_iteration(idempotent=True)
    async def import_notes(self, state: ImportState, context: JobIterationContext[ImportInput]) -> Finish[ImportState]:
        return Finish(state)


class PlainModel(BaseModel):
    pass


# Other names for the plain model or a list of it
AliasOfPlainModel = TypeAliasType("AliasOfPlainModel", list[PlainModel])
NewTypeOfPlainModel = NewType("NewTypeOfPlainModel", PlainModel)

# Type variables that allow the plain model
ConstrainedT = TypeVar("ConstrainedT", int, PlainModel)
PlainModelT = TypeVar("PlainModelT", bound=PlainModel)


class ForbiddingInput(InputModel):
    model_config = ConfigDict(extra="forbid")


class ForbiddingState(StateModel):
    model_config = ConfigDict(extra="forbid")


class DroppingState(StateModel):
    model_config = ConfigDict(extra="ignore")


@dataclasses.dataclass
class PlainDataclass:
    value: int = 0


@dataclasses.dataclass
class DataclassWithForbiddingModel:
    class_variable: ClassVar[int] = 0
    model: ForbiddingInput = dataclasses.field(default_factory=ForbiddingInput)


class PlainTypedDict(TypedDict):
    value: int


class ForbiddingTypedDict(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid")  # pyrefly: ignore
    value: int


class PlainNamedTuple(NamedTuple):
    value: int = 0


class PairWithPlainModel(NamedTuple):
    left: int
    right: PlainModel


class OpenBoundState(StateModel, Generic[PlainModelT]):
    items: list[PlainModelT]


class OpenConstrainedState(StateModel, Generic[ConstrainedT]):
    item: ConstrainedT


class TreeState(StateModel):
    children: list["TreeState"]
    free_value: JsonValue = None
    leaf: "LeafState | None" = None


class LeafState(StateModel):
    plain: PlainModel | None = None


class UnfinishedInput(InputModel):
    value: "MissingClass"  # noqa: F821  # pyrefly: ignore[unknown-name]


class UnfinishedState(StateModel):
    value: "MissingClass"  # noqa: F821  # pyrefly: ignore[unknown-name]


def make_registry(**settings: Any) -> JobDefinitionRegistry:
    return JobDefinitionRegistry(JobSchedulerSettings(**settings))


def make_definition_with_models(input_model: Any, state_model: Any) -> JobDefinition[Any, Any]:
    class ImportAnything(JobDefinitionBase[input_model, state_model]):
        name = "import-anything"
        kind = JobKind.LATENCY_SENSITIVE
        state_version = 1
        running_time_limit_seconds = 300

    return ImportAnything()


def make_definition_with_attribute(attribute_name: str, value: object) -> JobDefinition[Any, Any]:
    definition_class: Any = type("ImportWithAttribute", (ImportContacts,), {attribute_name: value})
    return definition_class()


def make_refusal_text(definition_class: type, problems: str) -> str:
    return f"The job definition is refused (`{definition_class.__qualname__}`: {problems})"


# ---- Main cases ----


@pytest.mark.main_case
def test_type_arguments_are_found_through_generic_base_that_fills_generic_model():
    class ImportPages(PagedJobDefinitionBase[ImportState]):
        name = "import-pages"
        kind = JobKind.LATENCY_SENSITIVE
        state_version = 1
        running_time_limit_seconds = 300

    registry = make_registry()
    registry.register(ImportPages())

    registered_definition = registry.find_by_name("import-pages")

    assert registered_definition is not None
    assert registered_definition.input_model is ImportInput
    assert registered_definition.state_model is PagedState[ImportState]


@pytest.mark.main_case
def test_job_scheduler_refuses_what_registry_refuses():
    job_scheduler = JobScheduler(
        create_async_engine("postgresql+psycopg://"),
        usage_guard=AlwaysGoUsageGuard(),
        settings=JobSchedulerSettings(),
    )
    job_scheduler.register(ImportContacts())

    with pytest.raises(SetupError) as error_info:
        job_scheduler.register(ImportContacts())

    assert str(error_info.value) == (
        "The job definition is refused (`ImportContacts`: its class is registered already)"
    )


@pytest.mark.main_case
def test_registered_name_of_another_class_is_refused():
    class ImportAgain(ImportContacts):
        pass

    registry = make_registry()
    registry.register(ImportContacts())

    with pytest.raises(SetupError) as error_info:
        registry.register(ImportAgain())

    assert str(error_info.value) == make_refusal_text(
        ImportAgain, "its name `import-contacts` is registered already, by `ImportContacts`"
    )


@pytest.mark.main_case
def test_job_iteration_that_is_not_idempotent_is_refused():
    class ImportOnce(ImportContacts):
        @override
        @job_iteration(idempotent=False)
        async def import_page(
            self, state: ImportState, context: JobIterationContext[ImportInput]
        ) -> Finish[ImportState]:
            return Finish(state)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(ImportOnce())

    assert str(error_info.value) == make_refusal_text(
        ImportOnce, "`import_page` is marked `idempotent=False`, which this release does not run"
    )


@pytest.mark.main_case
def test_several_job_iterations_with_own_pick_iteration_are_allowed():
    class ImportAndPick(ImportInTwoSteps):
        @override
        def pick_iteration(self, state: ImportState, job_input: ImportInput) -> Any:
            return self.import_notes

    registry = make_registry()

    registry.register(ImportAndPick())

    assert registry.find_by_class(ImportAndPick) is not None


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("nested_class", "problem"),
    [
        pytest.param(ForbiddingTypedDict, "`ForbiddingTypedDict` in the input forbids unknown fields", id="typed-dict"),
        pytest.param(
            DataclassWithForbiddingModel, "`ForbiddingInput` in the input forbids unknown fields", id="in-dataclass"
        ),
        pytest.param(
            PlainNamedTuple,
            "`PlainNamedTuple` in the input is a named tuple, which refuses a value with one more field",
            id="named-tuple",
        ),
    ],
)
def test_class_in_input_that_refuses_unknown_fields_is_refused(nested_class: Any, problem: str):
    class NestingInput(InputModel):
        nested: list[nested_class]

    definition = make_definition_with_models(NestingInput, ImportState)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    assert str(error_info.value) == make_refusal_text(type(definition), problem)


@pytest.mark.main_case
def test_plain_models_dataclasses_and_typed_dicts_in_input_are_allowed():
    class NestingInput(InputModel):
        model: PlainModel = PlainModel()
        plain: PlainDataclass | None = None
        typed_dict: PlainTypedDict | None = None

    registry = make_registry()

    registry.register(make_definition_with_models(NestingInput, ImportState))

    assert registry.find_by_name("import-anything") is not None


@pytest.mark.main_case
@pytest.mark.parametrize(
    ("refused_class", "problem"),
    [
        pytest.param(
            ForbiddingState,
            '`ForbiddingState` in the state does not keep unknown fields, since its `extra` is not `"allow"`',
            id="forbidding-model",
        ),
        pytest.param(
            PlainDataclass,
            "`PlainDataclass` in the state is a dataclass, which does not keep unknown fields",
            id="dataclass",
        ),
        pytest.param(
            PlainTypedDict,
            "`PlainTypedDict` in the state is a `TypedDict`, which does not keep unknown fields",
            id="typed-dict",
        ),
    ],
)
def test_class_in_state_that_loses_unknown_fields_is_refused(refused_class: Any, problem: str):
    class NestingState(StateModel):
        nested: refused_class

    definition = make_definition_with_models(ImportInput, NestingState)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    assert str(error_info.value) == make_refusal_text(type(definition), problem)


@pytest.mark.main_case
@pytest.mark.parametrize(
    "annotation",
    [
        dict[str, list[Annotated[PlainModel | None, Field()]]],
        AliasOfPlainModel,
        PagedState[Any] | PlainModel,
        NewTypeOfPlainModel,
        OpenBoundState,
        OpenConstrainedState,
    ],
    ids=str,
)
def test_model_is_found_inside_other_types(annotation: Any):
    class InnerState(StateModel):
        value: annotation

    class NestingState(StateModel):
        inner: InnerState

    definition = make_definition_with_models(ImportInput, NestingState)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    assert str(error_info.value) == make_refusal_text(
        type(definition), "`PlainModel` in the state is not built on `StateModel`"
    )


# ---- Side cases ----


@pytest.mark.side_case
def test_queue_name_of_40_bytes_is_allowed():
    registry = make_registry()

    registry.register(make_definition_with_attribute("queue", "q" * 40))

    assert registry.find_by_name("import-contacts") is not None


@pytest.mark.side_case
@pytest.mark.parametrize(
    "queue",
    [
        pytest.param("q" * 41, id="41-characters"),
        pytest.param("é" * 20 + "q", id="41-bytes-in-21-characters"),
    ],
)
def test_queue_name_above_40_bytes_is_refused(queue: str):
    definition = make_definition_with_attribute("queue", queue)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    assert str(error_info.value) == make_refusal_text(
        type(definition), f"`queue` is `{queue}`, which is longer than 40 bytes in UTF-8"
    )


@pytest.mark.side_case
def test_type_arguments_are_found_behind_mixins_without_type_arguments():
    class CountingMixin:
        pass

    class LoggingMixin(JobDefinition):  # pyrefly: ignore[implicit-any-type-argument]
        pass

    class ImportAndLog(CountingMixin, LoggingMixin, JobDefinitionBase[ImportInput, ImportState]):
        name = "import-and-log"
        kind = JobKind.LATENCY_SENSITIVE
        state_version = 1
        running_time_limit_seconds = 300

    registry = make_registry()
    registry.register(ImportAndLog())

    registered_definition = registry.find_by_name("import-and-log")

    assert registered_definition is not None
    assert registered_definition.input_model is ImportInput
    assert registered_definition.state_model is ImportState


@pytest.mark.side_case
def test_every_attribute_that_is_not_set_is_named():
    class ImportNothing(JobDefinitionBase[ImportInput, ImportState]):
        pass

    with pytest.raises(SetupError) as error_info:
        make_registry().register(ImportNothing())

    assert str(error_info.value) == make_refusal_text(
        ImportNothing,
        "`name` is not set; `kind` is not set; `state_version` is not set; `running_time_limit_seconds` is not set",
    )


@pytest.mark.side_case
@pytest.mark.parametrize("limit_seconds", [1, HIGHEST_LIMIT_SECONDS])
def test_running_time_limit_at_its_bounds_is_allowed(limit_seconds: int):
    registry = make_registry(latency_sensitive_job_max_wait_seconds=MAX_WAIT_SECONDS)

    registry.register(make_definition_with_attribute("running_time_limit_seconds", limit_seconds))

    assert registry.find_by_name("import-contacts") is not None


# With a higher limit, a submitted job that loses its worker could outlast the longest wait, and end as failed.
@pytest.mark.side_case
def test_running_time_limit_above_highest_one_is_refused():
    definition = make_definition_with_attribute("running_time_limit_seconds", HIGHEST_LIMIT_SECONDS + 1)

    with pytest.raises(SetupError) as error_info:
        make_registry(latency_sensitive_job_max_wait_seconds=MAX_WAIT_SECONDS).register(definition)

    assert str(error_info.value) == make_refusal_text(
        type(definition),
        "`running_time_limit_seconds` plus 95 is not below `latency_sensitive_job_max_wait_seconds`",
    )


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("attribute_name", "value", "problem"),
    [
        pytest.param("name", ["import"], "`name` is not a text of at least one character", id="name-unhashable"),
        pytest.param("name", "", "`name` is not a text of at least one character", id="name-empty"),
        pytest.param("kind", "latency-sensitive", "`kind` is not a `JobKind`", id="kind-text"),
        pytest.param("state_version", True, "`state_version` is not an `int`", id="version-bool"),
        pytest.param(
            "running_time_limit_seconds", "300", "`running_time_limit_seconds` is not an `int`", id="limit-text"
        ),
        pytest.param(
            "running_time_limit_seconds", True, "`running_time_limit_seconds` is not an `int`", id="limit-bool"
        ),
        pytest.param("queue", 5, "`queue` is neither a text nor None", id="queue-number"),
    ],
)
def test_attribute_of_other_type_is_refused(attribute_name: str, value: object, problem: str):
    definition = make_definition_with_attribute(attribute_name, value)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    assert str(error_info.value) == make_refusal_text(type(definition), problem)


@pytest.mark.side_case
def test_job_definition_without_job_iteration_is_refused():
    class ImportWithoutIteration(JobDefinition[ImportInput, ImportState]):
        name = "import-without-iteration"
        kind = JobKind.LATENCY_SENSITIVE
        state_version = 1
        running_time_limit_seconds = 300

        def get_target(self, job_input: ImportInput) -> str:
            return ""

        def get_resources(self, tenant: str, job_input: ImportInput) -> ResourceUses:
            return ResourceUses()

        def make_first_state(self, job_input: ImportInput) -> ImportState:
            return ImportState()

    with pytest.raises(SetupError) as error_info:
        make_registry().register(ImportWithoutIteration())

    assert str(error_info.value) == make_refusal_text(
        ImportWithoutIteration, "no method is marked with `job_iteration`"
    )


@pytest.mark.side_case
def test_override_of_job_iteration_without_mark_is_refused():
    class ImportFast(ImportContacts):
        @override
        async def import_page(
            self, state: ImportState, context: JobIterationContext[ImportInput]
        ) -> Finish[ImportState]:
            return Finish(state)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(ImportFast())

    assert str(error_info.value) == make_refusal_text(
        ImportFast, "`import_page` overrides a job iteration and is not marked with `job_iteration` itself"
    )


@pytest.mark.side_case
def test_several_job_iterations_without_own_pick_iteration_are_refused():
    with pytest.raises(SetupError) as error_info:
        make_registry().register(ImportInTwoSteps())

    assert str(error_info.value) == make_refusal_text(
        ImportInTwoSteps,
        "it has several job iterations (`import_page`, `import_notes`) and does not override `pick_iteration`",
    )


# A job definition that holds a mocked client in a test would otherwise be refused.
@pytest.mark.side_case
def test_class_attribute_that_answers_every_name_is_no_job_iteration():
    class ImportWithClient(ImportContacts):
        client = Mock()

    registry = make_registry()

    registry.register(ImportWithClient())

    assert registry.find_by_class(ImportWithClient) is not None


@pytest.mark.side_case
def test_type_arguments_that_are_no_classes_are_refused():
    class ImportUnknown(JobDefinitionBase):  # pyrefly: ignore[implicit-any-type-argument]
        name = "import-unknown"
        kind = JobKind.LATENCY_SENSITIVE
        state_version = 1
        running_time_limit_seconds = 300

    with pytest.raises(SetupError) as error_info:
        make_registry().register(ImportUnknown())

    assert str(error_info.value) == make_refusal_text(
        ImportUnknown, "the type argument for the input is not a class; the type argument for the state is not a class"
    )


@pytest.mark.side_case
def test_input_that_is_not_built_on_input_model_is_refused():
    definition = make_definition_with_models(PlainModel, ImportState)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    assert str(error_info.value) == make_refusal_text(
        type(definition), "the input `PlainModel` is not built on `InputModel`"
    )


@pytest.mark.side_case
def test_state_that_is_no_model_is_refused():
    definition = make_definition_with_models(ImportInput, PlainDataclass)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    assert str(error_info.value) == make_refusal_text(
        type(definition), "the state `PlainDataclass` is not built on `StateModel`"
    )


@pytest.mark.side_case
def test_model_inside_named_tuple_is_found():
    class NestingState(StateModel):
        pair: PairWithPlainModel

    definition = make_definition_with_models(ImportInput, NestingState)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    assert str(error_info.value) == make_refusal_text(
        type(definition),
        "`PairWithPlainModel` in the state is a named tuple, which refuses a value with one more field;"
        " `PlainModel` in the state is not built on `StateModel`",
    )


# The bound allows a plain model that the state never holds here, so a correct job definition would be refused.
@pytest.mark.side_case
def test_bound_of_type_variable_with_argument_is_not_walked():
    class NestingState(StateModel):
        items: ListOfModels[ImportState]

    registry = make_registry()

    registry.register(make_definition_with_models(ImportInput, NestingState))

    assert registry.find_by_name("import-anything") is not None


# A walk that visits such a model again and again would never end.
@pytest.mark.side_case
def test_model_that_holds_itself_and_later_class_is_walked_once():
    definition = make_definition_with_models(ImportInput, TreeState)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    assert str(error_info.value) == make_refusal_text(
        type(definition), "`PlainModel` in the state is not built on `StateModel`"
    )


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("input_model", "state_model", "place"),
    [
        pytest.param(UnfinishedInput, ImportState, "input", id="input"),
        pytest.param(ImportInput, UnfinishedState, "state", id="state"),
    ],
)
def test_annotation_that_names_no_class_is_refused(input_model: Any, state_model: Any, place: str):
    definition = make_definition_with_models(input_model, state_model)

    with pytest.raises(SetupError) as error_info:
        make_registry().register(definition)

    # Python and Pydantic word the rest.
    own_text, _, error_text = str(error_info.value).partition(" cannot be resolved (")
    assert own_text == (
        f"The job definition is refused (`{type(definition).__qualname__}`: an annotation in the {place}"
    )
    assert "MissingClass" in error_text


@pytest.mark.side_case
def test_refusal_names_every_problem():
    class ImportWrongly(JobDefinitionBase[ForbiddingInput, DroppingState]):
        name = "import-wrongly"
        kind = JobKind.BATCH
        state_version = 1
        running_time_limit_seconds = 0
        queue = "procrastinate_iteration.system"

    with pytest.raises(SetupError) as error_info:
        make_registry().register(ImportWrongly())

    assert str(error_info.value) == make_refusal_text(
        ImportWrongly,
        "`kind` is `JobKind.BATCH`, which this release does not run;"
        " `queue` is `procrastinate_iteration.system`, which is only for the package's own work;"
        " `running_time_limit_seconds` is below 1;"
        " `ForbiddingInput` in the input forbids unknown fields;"
        ' `DroppingState` in the state does not keep unknown fields, since its `extra` is not `"allow"`',
    )


# ---- Rare cases ----


# A host app has to catch the refusal and go on with the same registry to get here. The test stays, since submitted
# jobs of a refused job definition would then run without a sign that something is wrong.
@pytest.mark.rare_case
def test_refused_job_definition_is_not_kept():
    class ImportInBatch(ImportContacts):
        kind = JobKind.BATCH

    registry = make_registry()

    with pytest.raises(SetupError):
        registry.register(ImportInBatch())

    assert registry.find_by_class(ImportInBatch) is None
    assert registry.find_by_name("import-contacts") is None
