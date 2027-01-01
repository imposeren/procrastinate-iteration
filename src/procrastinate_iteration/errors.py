"""The typed errors of a failed call to an external service, and the errors that the package raises.

Docs: architecture/jobs/retries-and-limits.md#typed-errors
Docs: architecture/setup.md
"""

from collections.abc import Mapping
from datetime import timedelta
from enum import StrEnum
from typing import Literal

from typing_extensions import override

from ._internal.argument_types import check_argument_type
from ._internal.base_errors import DetailedError, ProcrastinateIterationError

__all__ = [
    "CallOutcome",
    "CostDoesNotFitError",
    "DatabaseNotMigratedError",
    "DatabaseUnreachableError",
    "ExternalCallError",
    "IsolationLevelError",
    "JobSchedulerError",
    "PermanentError",
    "ProcrastinateIterationError",
    "RateLimitedError",
    "SavedStateFieldError",
    "SetupError",
    "TemporaryError",
    "ThrottleScope",
    "WorkerEndedError",
]


class CallOutcome(StrEnum):
    """Whether a failed call may have taken effect in the external service."""

    NO_EFFECT = "no-effect"
    """The call changed nothing.

    This holds for a request that the service rejected, such as with most 4xx, for a refused connection, and
    for an error raised before the call went out.
    """

    UNKNOWN = "unknown"
    """The call may have taken effect, such as after a timeout or a 5xx."""


class ThrottleScope(StrEnum):
    """What an external service throttled with a rate limit."""

    SERVICE = "service"
    """All of the host app's calls to the external service.

    The host app is the app that uses this package, not a server.
    """

    TENANT = "tenant"
    """Only the calls for the tenant of the failed call."""


class ExternalCallError(ProcrastinateIterationError):
    """The base of the typed errors, by which the package learns how a call to an external service failed.

    The host app's code that calls the service turns the service's own error into one of the subclasses
    `RateLimitedError`, `TemporaryError` and `PermanentError`. A host app never raises this base itself. When a
    typed error leaves a job iteration, its class decides what happens to the submitted job. Any other
    exception is an unexpected error, which is retried like a temporary one. So is an error of a host app's own subclass
    whose constructor does not call the one of its base.
    """

    outcome: CallOutcome
    """Whether the call may have taken effect in the external service."""


class RateLimitedError(ExternalCallError):
    """The external service refused the call because of a rate limit.

    When it leaves a job iteration, the submitted job waits and then runs the job iteration again. The error does
    not count toward the limit on temporary errors.
    """

    scope: ThrottleScope
    """See `__init__`."""

    retry_after: timedelta | None
    """See `__init__`."""

    def __init__(
        self,
        *,
        scope: ThrottleScope,
        retry_after: timedelta | None = None,
        outcome: CallOutcome = CallOutcome.NO_EFFECT,
    ) -> None:
        """Make the error, whose text holds all three arguments.

        Args:
            scope: What the external service throttled.
            retry_after: The wait time that the service gave, such as in its `Retry-After` header. None when it
                gave none: the package then takes a delay from its settings. More than 365 days count as 365 days.
            outcome: Whether the call may have taken effect.

        Raises:
            TypeError: An argument has a wrong type. The text names the argument.
        """
        check_argument_type("scope", scope, ThrottleScope)
        check_argument_type("retry_after", retry_after, timedelta, allow_none=True)
        check_argument_type("outcome", outcome, CallOutcome)
        super().__init__("The external service refused the call because of a rate limit")
        self.scope = scope
        self.retry_after = retry_after
        self.outcome = outcome

    @override
    def __str__(self) -> str:
        """Return the message with the scope, the wait time and the outcome."""
        wait_text = "not given" if self.retry_after is None else str(self.retry_after)
        return f"{super().__str__()} (scope: {self.scope}, retry after: {wait_text}, outcome: {self.outcome})"


class TemporaryError(ExternalCallError):
    """The call failed in a way that may pass, such as a 5xx, a timeout or a refused connection.

    When it leaves a job iteration, the job iteration runs again after a growing delay. Several in a row for the same
    job iteration end the submitted job (`JobSchedulerSettings.job_max_temporary_errors`).
    """

    def __init__(self, *, outcome: CallOutcome) -> None:
        """Make the error, whose text holds the outcome.

        Args:
            outcome: Whether the call may have taken effect. It has no default, since a refused connection means
                "no effect" and a timeout or a 5xx means "unknown".

        Raises:
            TypeError: An argument has a wrong type. The text names the argument.
        """
        check_argument_type("outcome", outcome, CallOutcome)
        super().__init__("The call to the external service failed in a way that may pass")
        self.outcome = outcome

    @override
    def __str__(self) -> str:
        """Return the message with the outcome."""
        return f"{super().__str__()} (outcome: {self.outcome})"


class PermanentError(ExternalCallError):
    """The call can never succeed, such as a change to a document that was deleted.

    When it leaves a job iteration, the submitted job ends as failed with the end cause `permanent-error`.
    """

    reason: str
    """See `__init__`."""

    item_name: str | None
    """See `__init__`."""

    def __init__(
        self,
        *,
        reason: str,
        item_name: str | None = None,
        outcome: CallOutcome = CallOutcome.NO_EFFECT,
    ) -> None:
        """Make the error, whose text holds the reason and the outcome.

        The text leaves the item's name out, since that may name something of a person.

        Args:
            reason: The host app's own short code, such as `document-deleted`. The job record keeps it.
            item_name: The host app's name for the thing that the error concerns. None when it concerns none. The job
                record keeps it.
            outcome: Whether the call may have taken effect.

        Raises:
            TypeError: An argument has a wrong type. The text names the argument.
        """
        check_argument_type("reason", reason, str)
        check_argument_type("item_name", item_name, str, allow_none=True)
        check_argument_type("outcome", outcome, CallOutcome)
        super().__init__("The call to the external service can never succeed")
        self.reason = reason
        self.item_name = item_name
        self.outcome = outcome

    @override
    def __str__(self) -> str:
        """Return the message with the reason and the outcome, without the item's name."""
        return f"{super().__str__()} (reason: {self.reason}, outcome: {self.outcome})"


class JobSchedulerError(ProcrastinateIterationError):
    """The base of the errors that the package raises to the host app.

    A wrong setting or a refused input raises `pydantic.ValidationError`, which does not have this base.
    The typed errors, which the host app raises, do not have it either.
    """


class SetupError(JobSchedulerError, DetailedError):
    """The set-up of the process is wrong, or a call came in the wrong phase of the job scheduler.

    Examples are a job definition that breaks a rule, a queue that is not served and a submit before
    the job scheduler is entered. The text says what is wrong, and never repeats the database address.

    `details` has the names and values of the mistake, such as the job definition's class and the rules that it breaks.
    It is None when the message says everything.
    """


class DatabaseUnreachableError(JobSchedulerError):
    """The worker run could not reach the database at its start, or the database refused the check.

    `error_class_name` tells the cases apart. A missing right, `InsufficientPrivilege`, does not go away by waiting.

    A host app that waits for its database catches this error, pauses and calls `JobScheduler.run_worker` again.
    """

    error_class_name: str
    """See `__init__`."""

    def __init__(self, *, error_class_name: str) -> None:
        """Make the error, whose text holds the class name and nothing of the database address.

        Args:
            error_class_name: The class name of the database's own error, such as `OperationalError` for a refused
                connection. It is `TimeoutError` when the check took too long.
        """
        super().__init__("The database cannot be reached or refused the check")
        self.error_class_name = error_class_name

    @override
    def __str__(self) -> str:
        """Return the message with the class name of the database's error."""
        return f"{super().__str__()} (error class: {self.error_class_name})"


class DatabaseNotMigratedError(JobSchedulerError):
    """The worker run found the database without something that the package or Procrastinate needs.

    That is a table or a column, or for Procrastinate also a function or a type of its schema.

    `JobScheduler.run_worker` may be called again once the migrations are applied.
    """

    incomplete_schema: Literal["procrastinate", "procrastinate_iteration"]
    """See `__init__`."""

    def __init__(self, *, incomplete_schema: Literal["procrastinate", "procrastinate_iteration"]) -> None:
        """Make the error, whose text holds whose schema is incomplete and nothing of the database address.

        Args:
            incomplete_schema: Whose schema lacks something. It is `procrastinate` when both lack something.
        """
        super().__init__("The database lacks a part of the schema that the worker needs")
        self.incomplete_schema = incomplete_schema

    @override
    def __str__(self) -> str:
        """Return the message with whose schema is incomplete."""
        return f"{super().__str__()} (incomplete schema: {self.incomplete_schema})"


class WorkerEndedError(JobSchedulerError):
    """The worker ended without a stop signal, such as after its heartbeat could not reach the database.

    Its cause is the worker's own exception, if there was one. An exception whose text could show a part of the database
    address is left out, and the log then has its class.

    Whatever started the process treats this as a failure and starts it again.
    """


class IsolationLevelError(JobSchedulerError):
    """A submit got a caller's session whose isolation level is not READ COMMITTED, or that is in autocommit mode.

    At a stricter level, two submits on one target could both be accepted. So they could in autocommit mode, where a
    lock ends with its statement.
    """


class CostDoesNotFitError(JobSchedulerError):
    """The usage guard answered a submit's `estimate` with a cost that does not fit.

    No job record is made.
    """

    cost_summary: Mapping[str, object]
    """See `__init__`."""

    def __init__(self, *, cost_summary: Mapping[str, object]) -> None:
        """Make the error, whose text says that the cost does not fit, and holds nothing of the summary.

        Args:
            cost_summary: The usage guard's own summary, for the host app's screen. The package does not read it, so
                it cannot tell what of it may be printed.
        """
        super().__init__("The cost of the submitted job does not fit what is left of its budgets")
        self.cost_summary = cost_summary


class SavedStateFieldError(JobSchedulerError):
    """A saved state has a wrong unknown field: one that a job iteration added or dropped, or any in a first state.

    The usual causes are a misspelled field name in `model_copy(update=...)` and a state that was built anew
    instead of copied. In a first state it is also a field whose stored name is not among the names that it reads, and a
    state of another model than the job definition's.
    """

    field_path: str
    """See `__init__`."""

    def __init__(self, *, field_path: str) -> None:
        """Make the error, whose text holds the field's path and no value of the saved state.

        Args:
            field_path: The field's name, with a dot between the levels, such as `cursor.tokn`.
        """
        super().__init__(
            "The saved state holds an unknown field that it may not hold, or lacks one that it has to keep"
        )
        self.field_path = field_path

    @override
    def __str__(self) -> str:
        """Return the message with the field's path."""
        return f"{super().__str__()} (field: `{self.field_path}`)"
