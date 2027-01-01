"""The log line of an ending, which a run of the loop and the recovery task write alike.

Docs: architecture/jobs/observability.md#logs
"""

import logging
from dataclasses import dataclass
from typing import ClassVar, assert_never

from procrastinate_iteration.submitted_jobs import EndCause, JobEnding, LastError, LastErrorKind, LimitName

from .host_app_calls.change_publisher import ChangedJob
from .logger_name import LOGGER_NAME
from .storage.job_records import get_terminal_status

logger = logging.getLogger(LOGGER_NAME)


@dataclass(frozen=True, slots=True, kw_only=True)
class EndingLogLine:
    """The log line of a terminal status with its end cause."""

    # An error tracker groups the lines by their text, so each problem that somebody must look at has one of its own.
    INFO_TEXT: ClassVar[str] = (
        "The submitted job %s of `%s` for the tenant %s ended as %s after %s calls to external services, with the end"
        " cause: %s"
    )

    SAVED_STATE_VERSION_TEXT: ClassVar[str] = (
        "The submitted job %s of `%s` for the tenant %s ended as failed after %s calls to external services, since its"
        " saved state has a version that this process cannot read. The end cause: %s"
    )

    RESCUES_LIMIT_TEXT: ClassVar[str] = (
        "The submitted job %s of `%s` for the tenant %s ended as failed after %s calls to external services, since its"
        " workers were killed too often. The end cause: %s"
    )

    LIMIT_AFTER_UNEXPECTED_ERROR_TEXT: ClassVar[str] = (
        "The submitted job %s of `%s` for the tenant %s ended as failed after %s calls to external services, since it"
        " reached a limit after an unexpected error. The end cause: %s"
    )

    LIMIT_AFTER_OVERRUN_TEXT: ClassVar[str] = (
        "The submitted job %s of `%s` for the tenant %s ended as failed after %s calls to external services, since it"
        " reached a limit after an overrun. The end cause: %s"
    )

    changed_job: ChangedJob
    """The submitted job."""

    ending: JobEnding
    """The ending."""

    last_error: LastError | None
    """The last error that the submitted job met, if any."""

    external_calls_count: int
    """The recorded calls to external services, over all runs."""

    unexpected_error: BaseException | None
    """The unexpected error that led to the ending, if this process caught one.

    Only a line of the level ERROR carries it.
    """

    def write(self) -> None:
        """Log the line, at the level ERROR when somebody must look at the host app's code or its deployment."""
        error_text = self.pick_error_text()
        if error_text is None:
            logger.info(
                self.INFO_TEXT,
                *self.changed_job.log_arguments,
                get_terminal_status(self.ending.cause),
                self.external_calls_count,
                self.describe_end_cause(),
            )
        else:
            logger.error(
                error_text,
                *self.changed_job.log_arguments,
                self.external_calls_count,
                self.describe_end_cause(),
                exc_info=self.unexpected_error,
            )

    def pick_error_text(self) -> str | None:
        """Return the text for an ending that points at the host app's code or its deployment, or None for another."""
        match self.ending.cause:
            case EndCause.SAVED_STATE_VERSION:
                return self.SAVED_STATE_VERSION_TEXT
            case EndCause.LIMIT if self.ending.limit_name is LimitName.RESCUES:
                return self.RESCUES_LIMIT_TEXT
            case EndCause.LIMIT if self.last_error is not None and self.last_error.kind is LastErrorKind.UNEXPECTED:
                return self.LIMIT_AFTER_UNEXPECTED_ERROR_TEXT
            case EndCause.LIMIT if self.last_error is not None and self.last_error.kind is LastErrorKind.OVERRUN:
                return self.LIMIT_AFTER_OVERRUN_TEXT
            case EndCause.LIMIT | EndCause.FINISHED | EndCause.PERMANENT_ERROR:
                return None
            case (
                EndCause.PARTLY_MADE
                | EndCause.FAILED_INPUT
                | EndCause.DEADLOCK_RULE
                | EndCause.RETIRED_DEFINITION
                | EndCause.CANCELLED_BY_PERSON
                | EndCause.SUPERSEDED
                | EndCause.CANCELLED_BY_HOST_APP
                | EndCause.SUBMITTED_JOBS_LIMIT
                | EndCause.COST
            ):
                raise NotImplementedError("This release writes no ending with this end cause", self.ending.cause)
            case _:
                assert_never(self.ending.cause)

    def describe_end_cause(self) -> str:
        """Return the end cause with what it carries, without the details and the name of an item."""
        ending = self.ending
        if ending.saved_state_version is not None:
            return f"{ending.cause} ({ending.saved_state_version})"
        if ending.limit_name is not None:
            return f"{ending.cause} ({ending.limit_name})"
        return ending.cause if ending.reason is None else f"{ending.cause} (`{ending.reason}`)"
