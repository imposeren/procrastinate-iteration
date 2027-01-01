"""The base class and the types for the job definitions of a host app.

A host app is the app that uses this package, not a server.

Docs: architecture/jobs/interfaces.md#what-a-job-definition-supplies
Docs: architecture/jobs/loop.md
Docs: architecture/jobs/releases.md#the-base-models
"""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import KW_ONLY, dataclass
from enum import StrEnum
from typing import Any, ClassVar, Generic, Protocol, TypeAlias, TypeVar

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from ._internal.argument_types import check_argument_type
from ._internal.job_definitions.job_iterations import find_job_iterations, mark_job_iteration
from .errors import SetupError
from .submitted_jobs import DoneWork
from .usage_guard import CallRecorder, UsageItem

CommitStep: TypeAlias = Callable[[AsyncSession], Awaitable[None]]
"""Code that reads and writes the host app's rows in the transaction of a checkpoint or an ending.

It gets the session of that transaction, and never commits it, rolls it back or closes it. It calls no external
service. It can run more than once in one process, so it changes nothing outside its transaction, such as a value in
memory. When it raises, the transaction is rolled back, and the error is handled as one of the job iteration, which
then runs again from the same state if the error allows a retry. The same holds for a step that ignores an error of the
database outside a savepoint of its own.

It has to end within `JobSchedulerSettings.job_iteration_timeout_seconds`, counted apart from the job iteration. One
that runs over gets an asyncio cancellation, and is handled like a job iteration that ran over.
"""


class InputModel(BaseModel):
    """The base of a job definition's input: ignores a field that it does not know.

    The input is stored as JSON once, and may be read by another release of the host app. So a field that is added later
    has a default. A field whose stored name is not among the names that it reads, such as one with only a
    `validation_alias`, loses its value without an error.

    The text of a `pydantic.ValidationError`, which `JobScheduler.submit` raises to its caller, leaves the values out,
    except the keys of a dict and the tag of a discriminated union. The package's own log lines name only the model, its
    fields and the kinds of the problems.
    """

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)


InputT = TypeVar("InputT", bound=InputModel)
"""The type of a job definition's input."""


class StateModel(BaseModel):
    """The base of a saved state and of every model in one: keeps a field that it does not know.

    During a deploy, workers of two releases read and write the same states, and an older one must not lose what a
    newer one added. So a job iteration makes the next state with `state.model_copy(update=...)` and never builds it
    anew, and a field that is added later has a default. `model_copy` does not check the values, and the package checks
    them when it saves the state.

    The text of a `pydantic.ValidationError` leaves out the same values as with `InputModel`, and so do the package's
    own log lines.
    """

    model_config = ConfigDict(extra="allow", frozen=True, hide_input_in_errors=True)


StateT = TypeVar("StateT", bound=StateModel)
"""The type of a job definition's saved state."""


@dataclass(frozen=True, slots=True)
class Continue(Generic[StateT]):
    """A job iteration's result: the next state, with more job iterations to come."""

    state: StateT
    """The next state, as a changed copy of the one that the job iteration got."""

    _: KW_ONLY

    commit_step: CommitStep | None = None
    """Runs in a checkpoint made at once, before the state is saved.

    What it writes commits with the state.
    """


@dataclass(frozen=True, slots=True)
class Finish(Generic[StateT]):
    """The last job iteration's result: the final state, and the submitted job ends as succeeded.

    Making one raises `TypeError` when `reason` is neither a text nor None.
    """

    state: StateT
    """The final state, which is saved with the ending."""

    _: KW_ONLY

    commit_step: CommitStep | None = None
    """Runs in the transaction that sets the terminal status.

    What it writes commits with the status.
    """

    reason: str | None = None
    """The job definition's own short code, which `JobEnding.reason` keeps."""

    details: Mapping[str, object] | None = None
    """JSON values of the job definition's own, which `JobEnding.details` keeps.

    They are never logged. A value that is no JSON value is an unexpected error of the job iteration.
    """

    def __post_init__(self) -> None:
        """Refuse a reason of a wrong type here, where it is an error of the job iteration."""
        check_argument_type("reason", self.reason, str, allow_none=True)


_JobIterationT = TypeVar("_JobIterationT", bound=Callable[..., Awaitable[Continue[Any] | Finish[Any]]])

IterationResult: TypeAlias = Continue[StateT] | Finish[StateT]
"""What a job iteration returns: `Continue`, or `Finish` as the last one."""


@dataclass(frozen=True, slots=True, kw_only=True)
class JobIterationContext(Generic[InputT]):
    """What the package hands a job iteration beside the state.

    The job's ID is in `get_running_job_context()`.
    """

    tenant: str
    """The tenant that the submit named."""

    job_input: InputT
    """The input of the submitted job."""

    call_recorder: CallRecorder
    """Where the job iteration notes each call to an external service, with `call_recorder.record(...)`."""


class JobIteration(Protocol[InputT, StateT]):
    """A bound method of a job definition that `job_iteration` marks."""

    def __call__(self, state: StateT, context: JobIterationContext[InputT], /) -> Awaitable[IterationResult[StateT]]:
        """Do one job iteration from the state.

        Args:
            state: The state that the job iteration before returned, or the first state.
            context: The tenant, the input and the call recorder.

        Returns:
            `Continue` with the next state, or `Finish` with the final one.
        """
        ...


def job_iteration(*, idempotent: bool) -> Callable[[_JobIterationT], _JobIterationT]:
    """Mark an async method of a job definition as a job iteration.

    The method takes the state and a `JobIterationContext`, and returns `Continue` or `Finish`. It is preferably one
    call to an external service, and has to end within `JobSchedulerSettings.job_iteration_timeout_seconds`. When it
    is retried after an error, the whole method runs again from the same state. It must not block the event loop for
    long, and lets an asyncio cancellation through.

    Args:
        idempotent: Whether running it twice leaves the same result as running it once. Its author answers for this,
            since nothing checks it. In this release `JobScheduler.register` refuses False.

    Returns:
        A decorator that returns the method unchanged, so a test calls the method directly.
    """

    def mark(method: _JobIterationT) -> _JobIterationT:
        mark_job_iteration(method, idempotent=idempotent)
        return method

    return mark


class JobKind(StrEnum):
    """How soon the submitted jobs of a job definition should start."""

    BATCH = "batch"
    """It may wait behind other work, for example a bulk import.

    In this release `JobScheduler.register` refuses it.
    """

    LATENCY_SENSITIVE = "latency-sensitive"
    """It should start soon, for example because a person waits for its result."""


class OverlapPreset(StrEnum):
    """A ready-made rule for a second submitted job of one tenant and job definition on the same target.

    A later release may add members, so a host app handles an unknown value with a fallback branch.
    """

    DECLINE = "decline"
    """The submit answers `SubmitDeclined` while the earlier submitted job has not ended."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Resource:
    """One thing of the host app that submitted jobs read and write.

    Every job definition that names the thing gives the same kind and ID, so neither holds anything of a job definition.
    """

    kind: str
    """The kind of thing, such as `crm-contact-list`."""

    id: str
    """The host app's own ID of the thing, and not an external service's.

    A thing that belongs to one tenant has that tenant in its ID. One that several tenants reach has one ID for all.
    """


@dataclass(frozen=True, slots=True, kw_only=True)
class ResourceUses:
    """The resources that one submitted job reads and writes, each from its first job iteration to its last."""

    reads: Sequence[Resource] = ()
    """The resources that it only reads."""

    writes: Sequence[Resource] = ()
    """The resources that it writes, those included that it also reads."""


class JobDefinition(ABC, Generic[InputT, StateT]):
    """The base of a job definition, with the models of its input and its saved state as type arguments.

    A subclass sets the class attributes, writes the abstract methods and marks at least one method with
    `job_iteration`:

        class ImportContacts(JobDefinition[ImportInput, ImportState]):
            name = "import-contacts"
            kind = JobKind.LATENCY_SENSITIVE
            state_version = 1
            running_time_limit_seconds = 300

    A host app registers one instance, and its constructor takes what the job definition needs of the host app, such as
    a client. That instance serves every submitted job of the process, several at the same time. So it keeps nothing of
    a single submitted job, which belongs in the saved state.

    `JobScheduler.register` raises `SetupError` in these cases:

    - `name`, `kind`, `state_version` or `running_time_limit_seconds` is not set, or a type argument is not a class.
    - `name` is not a text or is empty, `kind` is not a `JobKind`, `state_version` or `running_time_limit_seconds` is
      not an `int` (a `bool` is none), or `queue` is neither a text nor None.
    - The input is not built on `InputModel`, or the state or a model in it is not built on `StateModel`.
    - A model in either forbids unknown fields, or one in the state drops them. A dataclass or a `TypedDict` in the
      state is refused too, since neither keeps an unknown field.
    - The input or the state holds a `NamedTuple`, at any depth, since it refuses a value with one more field.
    - An annotation in the input or the state names a class that cannot be found.
    - No method is marked as a job iteration, or several are and `pick_iteration` is not overridden.
    - A method overrides a job iteration and is not marked with `job_iteration` itself.
    - A job iteration is marked `idempotent=False`, or `kind` is `JobKind.BATCH`. Only this release refuses these two.
    - `running_time_limit_seconds` is out of its bounds, or `queue` is
      `procrastinate_iteration.system` or longer than 40 bytes in UTF-8.
    """

    # Set by every job definition: what it is, then its limits across releases and in time
    name: ClassVar[str]
    """The registered name.

    It stays the same across releases and moves of the code, since stored jobs hold it.
    """

    kind: ClassVar[JobKind]
    """Whether its submitted jobs are latency-sensitive jobs or batch jobs."""

    state_version: ClassVar[int]
    """The schema version of the saved state.

    Raise it only for an incompatible change, such as a field that changes its type or its meaning. Every unfinished
    submitted job with another version then ends as failed.
    """

    running_time_limit_seconds: ClassVar[int]
    """How long workers may run one submitted job in total, its waits left out.

    It is at least 1. With 95 seconds added, the time of one rescue, it is below
    `JobSchedulerSettings.latency_sensitive_job_max_wait_seconds`.
    """

    # Optional: who hears of it, where it runs, and what a second submit does
    is_watched: ClassVar[bool] = False
    """Whether the publishing hook is called for its submitted jobs."""

    queue: ClassVar[str | None] = None
    """The queue of its submitted jobs, one of `JobSchedulerSettings.served_queues`.

    Its name has at most 40 bytes in UTF-8.

    None is the default queue of its kind, which `JobSchedulerSettings.served_queues` holds by default.
    """

    overlap_rule: ClassVar[OverlapPreset] = OverlapPreset.DECLINE
    """What a submit does when the tenant has an unfinished submitted job of this job definition on the same target."""

    @abstractmethod
    def get_target(self, job_input: InputT) -> str:
        """Return what the submitted job works on, so that a second one of the tenant on it is found.

        The package sets no limit on the length, and a target that the database refuses raises the
        database's own error from `submit`. An empty target is an ordinary value.

        Args:
            job_input: The input of the submit.
        """

    @abstractmethod
    def get_resources(self, tenant: str, job_input: InputT) -> ResourceUses:
        """Return the resources that the submitted job reads and writes, each of them once.

        This release does not call it. A later one takes locks on these resources.

        Args:
            tenant: The tenant of the submit.
            job_input: The input of the submit.
        """

    @abstractmethod
    def make_first_state(self, job_input: InputT) -> StateT:
        """Make the saved state that the first job iteration gets.

        It copies each setting that shapes the stepping, such as a page size, so a deploy that changes the setting does
        not make a running submitted job skip or repeat work. It runs in the transaction of the submit.

        Args:
            job_input: The input of the submit.
        """

    async def get_job_usage_items(self, tenant: str, job_input: InputT, session: AsyncSession) -> Sequence[UsageItem]:
        """Return the usage items of a whole submitted job, for the cost check of the submit.

        Args:
            tenant: The tenant of the submit.
            job_input: The input of the submit.
            session: The session of the submit's transaction, to read the host app's own rows. Never commit it.

        Returns:
            The usage items. Empty, as from the base method, means that there is no cost check.
        """
        return ()

    def get_iteration_usage_items(self, state: StateT, job_input: InputT) -> Sequence[UsageItem]:
        """Return the usage items of the job iteration that runs next, by which the usage guard paces it.

        Override it when a job iteration calls an external service. Calls that a job iteration records without usage
        items are not paced, and go to the usage guard's `report`. An error of this method is an unexpected error of the
        submitted job, and counts toward the limit on temporary errors.

        Args:
            state: The state that the job iteration will get.
            job_input: The input of the submitted job.

        Returns:
            The usage items. Empty, as from the base method, means that the job iteration calls no external service.
        """
        return ()

    def get_done_work(self, state: StateT, job_input: InputT) -> DoneWork | None:
        """Work the done work out of a state, for the progress summary.

        At a checkpoint, an error of this method is an unexpected error of the submitted job. In a yield or an ending,
        the error is logged, and the done work that was saved last stays. An answer that is neither a `DoneWork` nor
        None counts as such an error.

        Args:
            state: The state that is about to be saved.
            job_input: The input of the submitted job.

        Returns:
            The done work. None, as from the base method, means that the job definition reports none.
        """
        return None

    def pick_iteration(self, state: StateT, job_input: InputT) -> JobIteration[InputT, StateT]:
        """Return the job iteration that runs next.

        A job definition with several job iterations overrides it.

        An error of this method is an unexpected error of the submitted job.

        Args:
            state: The state that the job iteration will get.
            job_input: The input of the submitted job.

        Returns:
            A bound method that `job_iteration` marks, such as `self.import_page`. The base method returns the only one.

        Raises:
            SetupError: From the base method, when not exactly one method is marked.
        """
        marked_names = [method.name for method in find_job_iterations(type(self)) if method.idempotent is not None]
        if len(marked_names) != 1:
            raise SetupError(
                "The base `pick_iteration` needs exactly one method marked with `job_iteration`",
                details=f"`{type(self).__qualname__}` has {len(marked_names)}",
            )
        return getattr(self, marked_names[0])
