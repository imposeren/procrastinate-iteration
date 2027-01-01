"""The usage guard's interface, and the recorder of the calls that it is told of.

Docs: architecture/usage-guard.md
"""

import asyncio
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Generic, Protocol, TypeVar

from ._internal.argument_types import check_argument_type
from .errors import CallOutcome, ExternalCallError, TemporaryError

_ReservationT = TypeVar("_ReservationT")


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageItem:
    """An operation of an external service and how often it is expected to be called."""

    operation_code: str
    """The operation code, with the external service as its prefix, such as `crm.contacts_page`."""

    count: int
    """How many calls are expected, or how many units with `is_count_of_units`."""

    is_count_of_units: bool = False
    """Whether `count` counts units, each of as many calls as the usage guard expects per unit.

    It is for a job definition that does not know the number of calls yet, such as the pages of three lists.
    """


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordedCall:
    """One call that went out to an external service, with its typed error when it failed.

    The call succeeded exactly when `error` is None and `has_unknown_result` is False.
    """

    operation_code: str
    """The operation code, as in `UsageItem.operation_code`."""

    error: ExternalCallError | None = None
    """The typed error of a failed call.

    None for a call that succeeded, and also with `has_unknown_result`. A call that the package cut at the longest
    job iteration time has a `TemporaryError` with an unknown outcome.
    """

    has_unknown_result: bool = False
    """Whether the call ended without a result that the package can read.

    True for a call that ended in an exception that is no typed error, or in a cancellation at a worker's stop.
    `error` is None then.
    """

    def __post_init__(self) -> None:
        """Refuse a call that has both a typed error and an unknown result."""
        if self.error is not None and self.has_unknown_result:
            raise ValueError("A call with a typed error has no unknown result")


@dataclass(slots=True)
class _NotedCall:
    """A call that went out, with what is known of its end so far."""

    operation_code: str
    result: RecordedCall | None = None
    """How the call ended, or None while it is open."""


class CallRecorder:
    """Collects the calls of one job iteration, or of one piece of the host app's work outside the job scheduler.

    A job iteration gets one in its `JobIterationContext`. For work outside the job scheduler, the host app (the app
    that uses this package; not a server) makes one, wraps each call in `record`, and passes `calls` to its usage
    guard's `settle` or `report`.
    """

    def __init__(self) -> None:
        """Make a recorder that holds no call yet."""
        self._noted_calls: list[_NotedCall] = []

    def record(self, operation_code: str) -> AbstractContextManager[None]:
        """Note a call of the operation now, and its failure once an exception leaves the block.

        Wrap exactly one call. A typed error is noted as `RecordedCall.error`, and any other exception or a
        cancellation only as `RecordedCall.has_unknown_result`. So the service's own error is turned
        into a typed one inside the block. Every exception passes through.

        Args:
            operation_code: The operation code, as in `UsageItem.operation_code`.

        Returns:
            The context manager for the block, to use with a plain `with`.
        """
        return self._note_call(operation_code)

    @property
    def calls(self) -> tuple[RecordedCall, ...]:
        """The calls noted so far, in their order.

        One that is still open has an unknown result.
        """
        return tuple(
            self._make_call_without_result(noted_call.operation_code)
            if noted_call.result is None
            else noted_call.result
            for noted_call in self._noted_calls
        )

    @contextmanager
    def _note_call(self, operation_code: str) -> Iterator[None]:
        """Note a call when the block starts, and its result when the block ends."""
        noted_call = _NotedCall(operation_code)
        self._noted_calls.append(noted_call)
        try:
            yield
        except ExternalCallError as error:
            noted_call.result = RecordedCall(operation_code=operation_code, error=error)
            raise
        except asyncio.CancelledError:
            noted_call.result = self._make_call_without_result(operation_code)
            raise
        except BaseException:
            noted_call.result = RecordedCall(operation_code=operation_code, has_unknown_result=True)
            raise
        noted_call.result = RecordedCall(operation_code=operation_code)

    def _make_call_without_result(self, operation_code: str) -> RecordedCall:
        """Return the form of a call that was cancelled or is still open."""
        if self._is_job_iteration_cut():
            return RecordedCall(operation_code=operation_code, error=TemporaryError(outcome=CallOutcome.UNKNOWN))
        return RecordedCall(operation_code=operation_code, has_unknown_result=True)

    def _is_job_iteration_cut(self) -> bool:
        """Return whether the package has cut the job iteration at its longest time.

        The recorder of a job iteration overrides it. Nothing cuts the host app's own work.
        """
        return False


@dataclass(frozen=True, slots=True, kw_only=True)
class Caller:
    """Who calls the usage guard, apart from the tenant."""

    is_latency_sensitive: bool
    """Whether the work should start soon, for example because a person waits for its result.

    True for a latency-sensitive job. Other work is batch work, which may wait behind other work, for example a bulk
    import.
    """

    key: str
    """Tells one `Caller` from another, and means nothing else.

    For a submitted job the package gives its ID in text form.
    """


@dataclass(frozen=True, slots=True)
class Go:
    """The usage guard's answer to `check`: the call may go out now."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Reserved(Generic[_ReservationT]):
    """The usage guard's answer "go" to `reserve`, with the handle to settle."""

    reservation: _ReservationT
    """The usage guard's own handle, which the package only hands back to `settle`."""


@dataclass(frozen=True, slots=True, kw_only=True)
class NotNow:
    """The usage guard's answer that the call may not go out now.

    Making one raises `TypeError` when `retry_at` is no `datetime` or `reason` is no text, and `ValueError` when
    `retry_at` has no time zone.
    """

    retry_at: datetime
    """When to ask again, as an aware time.

    One that is not in the future is taken as one second from now, and one that is more than 365 days away as 365 days
    from now. One without a time zone is refused.
    """

    reason: str
    """A short code of the usage guard's own, such as `low-budget`.

    `SubmittedJob.usage_guard_reason` shows it, and so do the logs, with U+FFFD in place of each character that
    PostgreSQL cannot hold.
    """

    def __post_init__(self) -> None:
        """Refuse a wrong value here, where the usage guard's own code is at fault."""
        check_argument_type("retry_at", self.retry_at, datetime)
        if self.retry_at.utcoffset() is None:
            raise ValueError("`retry_at` has to have a time zone")
        check_argument_type("reason", self.reason, str)


@dataclass(frozen=True, slots=True, kw_only=True)
class CostEstimate:
    """The usage guard's answer to `estimate`."""

    fits: bool
    """Whether the cost fits what is left.

    If not, the submit raises `CostDoesNotFitError`.
    """

    summary: Mapping[str, object] = field(default_factory=dict[str, object])
    """The cost in the usage guard's own form, for a screen, or empty when there is no cost to show."""


class UsageGuard(Protocol[_ReservationT]):
    """What the host app's usage guard implements, and the package calls.

    It says whether a call to an external service may go out now, and is told what each call used. The type parameter
    is the type of its own reservations.

    No method gets a session of the package. `estimate` is called inside the transaction of a submit, so a usage guard
    that uses a connection of the same pool there makes the submit hold two. The other methods are called outside
    any transaction of the package. A usage guard answers and does not raise. What an error does all the same is
    said at each method.

    Each call may take `JobSchedulerSettings.usage_guard_timeout_seconds`. One that takes longer gets an asyncio
    cancellation and counts as an error, also when the usage guard swallows the cancellation and answers late.
    """

    async def estimate(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> CostEstimate:
        """Say whether a whole submitted job's cost fits the budgets compared at submit, and take nothing.

        An error reaches the caller of the submit. When the call takes too long, that is a `TimeoutError`.

        Args:
            tenant: The tenant of the submit.
            caller: Who calls the usage guard. Its `key` is the ID that the submitted job gets when it is accepted.
            items: What `JobDefinition.get_job_usage_items` gave, never empty.

        Returns:
            Whether the cost fits, with a summary for a screen. When no budget applies, the cost fits and the
            summary is empty.
        """
        ...

    async def check(self, tenant: str, caller: Caller, items: Sequence[UsageItem]) -> Go | NotNow:
        """Say whether the next calls could go out now, from the same state as `reserve`.

        Take and promise nothing.

        An error is logged, and the submitted job waits for the first retry delay.

        Args:
            tenant: The tenant of the submitted job.
            caller: Who calls the usage guard.
            items: The usage items of the next job iteration.

        Returns:
            "Go", or "not now" with a time to ask again.
        """
        ...

    async def reserve(
        self, tenant: str, caller: Caller, items: Sequence[UsageItem]
    ) -> Reserved[_ReservationT] | NotNow:
        """Set the cost of the items aside right before the calls, or answer "not now", and never wait.

        A reservation that is never settled, as after a killed worker, stays charged and lapses after a time that the
        usage guard sets. After an error the job iteration does not run, and the error is an unexpected error. A
        reservation that comes only after the call was cut is not settled either.

        Args:
            tenant: The tenant of the submitted job.
            caller: Who calls the usage guard.
            items: The usage items of the job iteration that runs next.

        Returns:
            "Go" with the reservation, or "not now" with a time to ask again.
        """
        ...

    async def settle(self, reservation: _ReservationT, calls: Sequence[RecordedCall] | None) -> float:
        """Charge what the calls used, once per reservation, and return the charged cost.

        When more was used than is left, keep the debt and answer later reserves with "not now". An error is logged,
        and the submitted job goes on.

        Args:
            reservation: The handle that `reserve` gave.
            calls: The calls that went out, the failed ones included. Empty when a finished job iteration made none.
                None when no call is known, since the job iteration failed before it noted one: charge what was set
                aside.

        Returns:
            The charged cost, as a number in the usage guard's own unit.
        """
        ...

    async def report(self, tenant: str | None, caller: Caller, calls: Sequence[RecordedCall]) -> None:
        """Take in calls that went out without a reservation.

        The package calls it for a job iteration that recorded calls without giving usage items. An error is logged,
        and the submitted job goes on.

        Args:
            tenant: The tenant of the calls. None when it is not known, which only the host app's own code passes.
            caller: Who made the calls.
            calls: The calls that went out, the failed ones included.
        """
        ...
