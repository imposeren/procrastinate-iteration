"""The helpers for calls to a usage guard.

Docs: architecture/usage-guard.md#who-asks
Docs: architecture/usage-guard.md#errors-of-a-usage-guard
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar, Self, TypeVar
from uuid import UUID

from sqlalchemy import ColumnElement, DateTime, case, func, literal

from procrastinate_iteration._internal.retries import LONGEST_GIVEN_WAIT
from procrastinate_iteration._internal.storage.stored_texts import make_storable_text
from procrastinate_iteration._internal.storage.tables import DATABASE_TIME
from procrastinate_iteration.definitions import JobKind
from procrastinate_iteration.errors import JobSchedulerError
from procrastinate_iteration.usage_guard import Caller, NotNow

from .cancellations import count_cancellations, is_cancelled_since

AnswerT = TypeVar("AnswerT")


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageGuardWait:
    """The wait of a submitted job after a "not now"."""

    WAIT_WITHOUT_FUTURE_RETRY_TIME: ClassVar[timedelta] = timedelta(seconds=1)
    """The wait after a "not now" whose retry time is not in the future."""

    due_at: ColumnElement[datetime]
    """The time at which the usage guard is asked again, for a statement: the database's clock decides."""

    usage_guard_reason: str | None
    """The code that the usage guard gave, in its stored form."""

    @classmethod
    def from_not_now(cls, not_now: NotNow) -> Self:
        """Make the wait that a "not now" asks for.

        Args:
            not_now: The usage guard's answer.

        Returns:
            The wait until the retry time of the answer, or for one second when that is not in the future. A time that
            is further away than `LONGEST_GIVEN_WAIT` becomes the one after that wait.
        """
        retry_at = literal(not_now.retry_at, DateTime(timezone=True))
        nearest_time = func.least(retry_at, DATABASE_TIME + LONGEST_GIVEN_WAIT, type_=DateTime(timezone=True))
        return cls(
            due_at=case(
                (retry_at > DATABASE_TIME, nearest_time), else_=DATABASE_TIME + cls.WAIT_WITHOUT_FUTURE_RETRY_TIME
            ),
            usage_guard_reason=make_storable_text(not_now.reason),
        )


def make_caller(job_id: UUID, kind: JobKind) -> Caller:
    """Make what a usage guard learns about a submitted job that calls it.

    Args:
        job_id: The submitted job's ID.
        kind: The kind of the submitted job.

    Returns:
        Who calls the usage guard.
    """
    return Caller(is_latency_sensitive=kind is JobKind.LATENCY_SENSITIVE, key=str(job_id))


async def call_usage_guard(call_operation: Callable[[], Awaitable[AnswerT]], *, timeout_seconds: int) -> AnswerT:
    """Call an operation of the usage guard for a limited time.

    A cancellation from outside that the usage guard swallows is the caller's to look for, since the answer that came
    all the same may be a reservation.

    Args:
        call_operation: Calls the operation.
        timeout_seconds: How long the call may take. One that hangs would keep a worker slot, the entries behind it, or
            the locks of a submit.

    Returns:
        The usage guard's answer.

    Raises:
        TimeoutError: The usage guard ran over its time, whatever it made of the cut.
        JobSchedulerError: The usage guard waited for something that was cancelled.
        asyncio.CancelledError: The current task was cancelled from outside meanwhile, and the call gave no answer. Its
            cause is the error that the usage guard raised in place of the cancellation, if any.
        Exception: What the usage guard raised.
    """
    earlier_cancellations_count = count_cancellations()
    overrun_error = TimeoutError(f"The usage guard took longer than {timeout_seconds} seconds for a call")
    timeout = asyncio.timeout(timeout_seconds)
    try:
        async with timeout:
            answer = await call_operation()
    except (Exception, asyncio.CancelledError) as error:
        if is_cancelled_since(earlier_cancellations_count):
            raise asyncio.CancelledError from (error if isinstance(error, Exception) else None)
        if timeout.expired():
            raise overrun_error from error
        if isinstance(error, asyncio.CancelledError):
            raise JobSchedulerError("The usage guard waited for something that was cancelled") from error
        raise
    # Asked for itself, since the usage guard may have ignored the cut
    if timeout.expired():
        raise overrun_error
    return answer


async def call_usage_guard_in_own_task(
    call_operation: Callable[[], Awaitable[AnswerT]], *, timeout_seconds: int
) -> AnswerT:
    """Call an operation of the usage guard as `call_usage_guard` does, for a task that does nothing else.

    When the task is cancelled and the usage guard then raises an error, the task ends with that error, and not as
    cancelled. So whoever holds the task can tell of the error.

    Args:
        call_operation: Calls the operation.
        timeout_seconds: How long the call may take.

    Returns:
        The usage guard's answer.

    Raises:
        asyncio.CancelledError: The task was cancelled, and the usage guard raised no error of its own.
        Exception: As from `call_usage_guard`, or what the usage guard raised after a cancellation.
    """
    try:
        return await call_usage_guard(call_operation, timeout_seconds=timeout_seconds)
    except asyncio.CancelledError as cancellation:
        if cancellation.__cause__ is not None:
            raise cancellation.__cause__ from None
        raise
