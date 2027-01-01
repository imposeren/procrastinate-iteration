"""The failure of a run, and the classification of its error.

Docs: architecture/jobs/retries-and-limits.md#one-retry-mechanism
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Self

from procrastinate_iteration.errors import CallOutcome, PermanentError, RateLimitedError, TemporaryError
from procrastinate_iteration.submitted_jobs import LastError, LastErrorKind


@dataclass(frozen=True, slots=True, kw_only=True)
class RunFailure:
    """Why a run cannot go on with its next job iteration now."""

    last_error: LastError
    """What the job record keeps of it."""

    error: BaseException | None
    """The exception, or None for a job iteration that went over its time and returned all the same."""

    is_logged: bool = False
    """Whether an error line of its own already has the exception.

    The line of a yield then leaves the traceback out.
    """

    has_prevented_save: bool = False
    """Whether the exception kept a state from being saved.

    It is then logged also when the permit is lost.
    """

    @classmethod
    def from_job_iteration_error(cls, error: Exception) -> Self:
        """Return the failure for an error that left a job iteration.

        A typed error that lacks what the loop reads of it is an unexpected one. A host app's subclass whose constructor
        does not call the one of its base makes such an error.

        Args:
            error: The error.

        Returns:
            The failure.
        """
        match error:
            case RateLimitedError(outcome=CallOutcome() as outcome, retry_after=timedelta() | None):
                last_error = LastError(kind=LastErrorKind.RATE_LIMITED, outcome=outcome)
            case TemporaryError(outcome=CallOutcome() as outcome):
                last_error = LastError(kind=LastErrorKind.TEMPORARY, outcome=outcome)
            case PermanentError(outcome=CallOutcome() as outcome, reason=str(), item_name=str() | None):
                last_error = LastError(kind=LastErrorKind.PERMANENT, outcome=outcome)
            case _:
                return cls.make_unexpected(error)
        return cls(last_error=last_error, error=error)

    @classmethod
    def make_unexpected(cls, error: BaseException, *, is_logged: bool = False) -> Self:
        """Return the failure for an error outside a job iteration, where a typed error means nothing either.

        Args:
            error: The error.
            is_logged: Whether an error line of its own already has it.

        Returns:
            The failure.
        """
        return cls(last_error=LastError(kind=LastErrorKind.UNEXPECTED, outcome=None), error=error, is_logged=is_logged)

    @classmethod
    def make_overrun(cls, error: Exception | None) -> Self:
        """Return the failure for a job iteration or a commit step that went over its time.

        Args:
            error: What it raised. None for a job iteration that returned all the same.

        Returns:
            The failure.
        """
        return cls(last_error=LastError(kind=LastErrorKind.OVERRUN, outcome=None), error=error)

    @property
    def unexpected_error(self) -> BaseException | None:
        """The exception when it is no typed error, for the traceback in a log line."""
        return self.error if self.last_error.kind is LastErrorKind.UNEXPECTED else None

    @property
    def counts_as_temporary_error(self) -> bool:
        """Whether it counts toward the limit on temporary errors, which a rate-limited error does not."""
        return self.last_error.kind in (LastErrorKind.TEMPORARY, LastErrorKind.UNEXPECTED, LastErrorKind.OVERRUN)
