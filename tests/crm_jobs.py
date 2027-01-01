"""Job definitions of a made-up service `crm`, the steps of their job iterations, and its usage guards.

Docs: architecture/jobs/interfaces.md#what-a-job-definition-supplies
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, TypeAlias

from sqlalchemy.ext.asyncio import AsyncSession
from typing_extensions import override

from procrastinate_iteration.definitions import (
    Continue,
    Finish,
    InputModel,
    IterationResult,
    JobDefinition,
    JobIterationContext,
    JobKind,
    Resource,
    ResourceUses,
    StateModel,
    job_iteration,
)
from procrastinate_iteration.errors import PermanentError
from procrastinate_iteration.submitted_jobs import DoneWork
from procrastinate_iteration.testing import AlwaysGoUsageGuard
from procrastinate_iteration.usage_guard import Caller, Go, NotNow, RecordedCall, Reserved, UsageItem


class ImportInput(InputModel):
    list_id: str = "customers"
    page_count: int = 1


class ImportState(StateModel):
    next_page: int = 1


UNSTORABLE_STATE = ImportState().model_copy(update={"next_page": "last"})
"""A state that its model refuses when it is read back."""

Step: TypeAlias = Callable[[ImportState, JobIterationContext[ImportInput]], Awaitable[Any]]
"""What one job iteration of an `ImportWithSteps` does."""


class ImportContacts(JobDefinition[ImportInput, ImportState]):
    """Imports the pages of a contact list, one per job iteration.

    Nobody watches it, and it has no cost check.
    """

    name = "import-contacts"
    kind = JobKind.LATENCY_SENSITIVE
    state_version = 1
    running_time_limit_seconds = 300

    def get_target(self, job_input: ImportInput) -> str:
        return job_input.list_id

    def get_resources(self, tenant: str, job_input: ImportInput) -> ResourceUses:
        return ResourceUses(writes=[Resource(kind="crm-contact-list", id=f"{tenant}/{job_input.list_id}")])

    def make_first_state(self, job_input: ImportInput) -> ImportState:
        return ImportState()

    @job_iteration(idempotent=True)
    async def import_page(
        self, state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        next_state = state.model_copy(update={"next_page": state.next_page + 1})
        return Finish(next_state) if state.next_page >= context.job_input.page_count else Continue(next_state)


class ImportWatchedContacts(ImportContacts):
    """`ImportContacts`, whose changes the publishing hook hears of."""

    name = "import-watched-contacts"
    is_watched = True


class ImportNotes(ImportContacts):
    """An import with a cost check, on the same targets as the others."""

    name = "import-notes"

    @override
    async def get_job_usage_items(
        self, tenant: str, job_input: ImportInput, session: AsyncSession
    ) -> Sequence[UsageItem]:
        return [UsageItem(operation_code="crm.notes_page", count=job_input.page_count)]


class ImportDeals(ImportContacts):
    """An import whose next job iteration reads every page that is left, so the usage guard is asked for these."""

    name = "import-deals"

    @override
    def get_iteration_usage_items(self, state: ImportState, job_input: ImportInput) -> Sequence[UsageItem]:
        return [UsageItem(operation_code="crm.deals_page", count=job_input.page_count - state.next_page + 1)]


class CheckingUsageGuard(AlwaysGoUsageGuard):
    """Notes what `check` is asked, and gives the answer that the test sets, or raises it."""

    def __init__(self, answer: Any, *, before_answer: Callable[[], Awaitable[object]] | None = None) -> None:
        self.answer = answer
        self.before_answer = before_answer
        # The tenant, the `Caller` and the usage items of each call
        self.check_calls: list[tuple[str, Caller, Sequence[UsageItem]]] = []

    @override
    async def check(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> Go | NotNow:
        self.check_calls.append((tenant, caller, items))
        if self.before_answer is not None:
            await self.before_answer()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@dataclass(frozen=True)
class ReserveOperation:
    tenant: str
    caller: Caller
    items: Sequence[UsageItem]


@dataclass(frozen=True)
class SettleOperation:
    reservation: object
    calls: Sequence[RecordedCall] | None


@dataclass(frozen=True)
class ReportOperation:
    tenant: str | None
    caller: Caller
    calls: Sequence[RecordedCall]


UsageGuardOperation: TypeAlias = ReserveOperation | SettleOperation | ReportOperation
"""What a `ReservingUsageGuard` was asked or told in one call."""


class ReservingUsageGuard(AlwaysGoUsageGuard):
    """Notes what the loop asks and tells, and gives the answers to `reserve` that the test sets, or raises them."""

    DEFAULT_RESERVATION: ClassVar = "reservation-1"
    """What each `reserve` gives as the reservation when the test sets no answers."""

    def __init__(
        self,
        *reserve_answers: Any,
        settle_or_report_error: BaseException | None = None,
        before_answer: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        """Take the answers to `reserve`, in their order.

        Without answers, each `reserve` gives `DEFAULT_RESERVATION`. Both `settle` and `report` raise the
        `settle_or_report_error`, if any. `before_answer` is awaited before each answer of the three operations.
        """
        self.reserve_answers = list(reserve_answers)
        self.settle_or_report_error = settle_or_report_error
        self.before_answer = before_answer
        self.operations: list[UsageGuardOperation] = []

    @override
    async def reserve(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> Any:
        self.operations.append(ReserveOperation(tenant=tenant, caller=caller, items=items))
        if self.before_answer is not None:
            await self.before_answer()
        answer = self.reserve_answers.pop(0) if self.reserve_answers else Reserved(reservation=self.DEFAULT_RESERVATION)
        if isinstance(answer, Exception):
            raise answer
        return answer

    @override
    async def settle(self, reservation: object, calls: Sequence[RecordedCall] | None) -> float:
        await self._settle_or_report(SettleOperation(reservation=reservation, calls=calls))
        return 0

    @override
    async def report(self, tenant: str | None, caller: Caller, calls: Sequence[RecordedCall]) -> None:
        await self._settle_or_report(ReportOperation(tenant=tenant, caller=caller, calls=calls))

    async def _settle_or_report(self, operation: SettleOperation | ReportOperation) -> None:
        if self.before_answer is not None:
            await self.before_answer()
        if self.settle_or_report_error is not None:
            raise self.settle_or_report_error
        self.operations.append(operation)


class ImportWithSteps(ImportContacts):
    """An import whose job iterations, over all runs, are the steps that a test gives."""

    name = "import-with-steps"

    def __init__(self, *steps: Step) -> None:
        self.steps = list(steps)
        self.received_states: list[ImportState] = []

    @override
    @job_iteration(idempotent=True)
    async def import_page(
        self, state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        self.received_states.append(state)
        return await self.steps.pop(0)(state, context)


class ImportWithFailingDoneWork(ImportWithSteps):
    @override
    def get_done_work(self, state: ImportState, job_input: ImportInput) -> DoneWork | None:
        raise RuntimeError("the done work failed")


class ImportDealsWithSteps(ImportWithSteps, ImportDeals):
    """`ImportWithSteps`, with the usage guard asked before each step."""

    name = "import-deals-with-steps"


async def go_on(state: ImportState, context: JobIterationContext[ImportInput]) -> IterationResult[ImportState]:
    """Finish a job iteration that is not the last one."""
    return Continue(state.model_copy(update={"next_page": state.next_page + 1}))


async def finish(state: ImportState, context: JobIterationContext[ImportInput]) -> IterationResult[ImportState]:
    return Finish(state.model_copy(update={"next_page": state.next_page + 1}))


async def wait_for_cancellation(
    state: ImportState, context: JobIterationContext[ImportInput]
) -> IterationResult[ImportState]:
    """Run until something cancels the job iteration, and let the cancellation through."""
    await asyncio.Event().wait()
    return Finish(state)


async def swallow_cancellation(
    state: ImportState, context: JobIterationContext[ImportInput]
) -> IterationResult[ImportState]:
    """Run until something cancels the job iteration, and return a result all the same."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        pass
    return Finish(state)


async def turn_cancellation_into_error(
    state: ImportState, context: JobIterationContext[ImportInput]
) -> IterationResult[ImportState]:
    """Run until something cancels the job iteration, and raise a permanent error in its place."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise PermanentError(reason="list-deleted") from None
    return Finish(state)


def make_failing_step(error: Exception) -> Step:
    async def fail(state: ImportState, context: JobIterationContext[ImportInput]) -> IterationResult[ImportState]:
        raise error

    return fail


def make_step_with_result(result: IterationResult[ImportState]) -> Step:
    async def return_result(
        state: ImportState, context: JobIterationContext[ImportInput]
    ) -> IterationResult[ImportState]:
        return result

    return return_result
