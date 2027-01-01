"""The log lines of one run of the loop.

Docs: architecture/jobs/observability.md#logs
"""

import logging
from datetime import timedelta
from typing import Literal

from procrastinate_iteration._internal.ending_log import EndingLogLine
from procrastinate_iteration._internal.logger_name import LOGGER_NAME
from procrastinate_iteration.submitted_jobs import JobEnding

from .run_failures import RunFailure
from .run_writes import RunProgress, StartedRun

logger = logging.getLogger(LOGGER_NAME)


class RunLog:
    """Writes the lines about the submitted job of one run.

    Each line names the submitted job, its job definition and its tenant.
    """

    def __init__(self, started_run: StartedRun) -> None:
        """Take the run.

        Args:
            started_run: What the begin of the run found.
        """
        self.started_run = started_run

    @property
    def job_log_arguments(self) -> tuple[object, ...]:
        """The arguments with which most lines name the submitted job: its ID, its job definition and its tenant."""
        return self.started_run.changed_job.log_arguments

    # What the run does

    def log_unknown_definition(self) -> None:
        """Log that this process does not know the job definition."""
        logger.warning(
            "The submitted job %s for the tenant %s does not run here, since this process does not know its job"
            " definition `%s`",
            self.started_run.job_id,
            self.started_run.tenant,
            self.started_run.job_definition_name,
        )

    def log_start(self) -> None:
        """Log the start of the submitted job."""
        logger.info("The submitted job %s of `%s` for the tenant %s started", *self.job_log_arguments)

    def log_yield_after_stop(self) -> None:
        """Log a yield because the worker is told to stop."""
        logger.info(
            "The submitted job %s of `%s` for the tenant %s yielded, since its worker is told to stop",
            *self.job_log_arguments,
        )

    def log_yield_after_not_now(self, usage_guard_reason: str | None) -> None:
        """Log a yield because the usage guard said "not now".

        Args:
            usage_guard_reason: The usage guard's own code, if any.
        """
        logger.info(
            'The submitted job %s of `%s` for the tenant %s yielded, since the usage guard said "not now" with the'
            " reason `%s`",
            *self.job_log_arguments,
            usage_guard_reason,
        )

    def log_yield_after_failure(self, failure: RunFailure, delay: timedelta) -> None:
        """Log a yield after an error, with the traceback of an unexpected one that has no line yet.

        Args:
            failure: The error.
            delay: The time until the next try.
        """
        logger.info(
            "The submitted job %s of `%s` for the tenant %s yielded for %s seconds after an error of the kind: %s",
            *self.job_log_arguments,
            delay.total_seconds(),
            failure.last_error.kind,
            exc_info=None if failure.is_logged else failure.unexpected_error,
        )

    def log_ending(
        self, ending: JobEnding, *, progress: RunProgress, unexpected_error: BaseException | None = None
    ) -> None:
        """Log a terminal status with its end cause.

        An error line carries an unexpected error that this run caught.

        Args:
            ending: The ending.
            progress: What was saved with it.
            unexpected_error: The unexpected error that led to it, if any.
        """
        EndingLogLine(
            changed_job=self.started_run.changed_job,
            ending=ending,
            last_error=progress.last_error,
            external_calls_count=progress.external_calls_count,
            unexpected_error=unexpected_error,
        ).write()

    def log_lost_permit(self) -> None:
        """Log that another Procrastinate job has the submitted job now, so this one stops."""
        logger.info(
            "The Procrastinate job %s stops without writing, since it lost its permit for the submitted job %s of `%s`"
            " for the tenant %s",
            self.started_run.permit.procrastinate_job_id,
            *self.job_log_arguments,
        )

    # What goes wrong in it

    def log_overrun(self, cut_part_label: Literal["job iteration", "commit step"], *, timeout_seconds: int) -> None:
        """Log the cut of a job iteration or of a commit step.

        Args:
            cut_part_label: Which of the two it is.
            timeout_seconds: The time after which it was cut.
        """
        logger.warning(
            "A %s of the submitted job %s of `%s` for the tenant %s was cut after %s seconds",
            cut_part_label,
            *self.job_log_arguments,
            timeout_seconds,
        )

    def log_usage_guard_error(self, operation_name: Literal["reserve", "settle", "report"]) -> None:
        """Log the error of the usage guard that is being handled.

        Args:
            operation_name: The operation that failed.
        """
        logger.exception(
            "The usage guard failed in `%s` for the submitted job %s of `%s` for the tenant %s",
            operation_name,
            *self.job_log_arguments,
        )

    def log_cut_of_usage_guard(self, operation_name: Literal["settle", "report"]) -> None:
        """Log that an operation of the usage guard took too long after a cancellation.

        Args:
            operation_name: The operation.
        """
        logger.error(
            "The usage guard did not end `%s` in time after a cancellation, for the submitted job %s of `%s` for the"
            " tenant %s",
            operation_name,
            *self.job_log_arguments,
        )

    def log_late_usage_guard_error(self, operation_name: Literal["settle", "report"], error: BaseException) -> None:
        """Log what the usage guard raised after its call was cut.

        Args:
            operation_name: The operation.
            error: The error.
        """
        logger.error(
            "The usage guard failed in `%s` after the call was cut, for the submitted job %s of `%s` for the tenant %s",
            operation_name,
            *self.job_log_arguments,
            exc_info=error,
        )

    def log_unstorable_state(self) -> None:
        """Log the error that is being handled, which kept the state from being stored."""
        logger.exception(
            "The state of the submitted job %s of `%s` for the tenant %s cannot be stored, so it goes on from the state"
            " that was saved last",
            *self.job_log_arguments,
        )

    def log_done_work_error(self) -> None:
        """Log the error of the done work that is being handled."""
        logger.exception(
            "The done work of the submitted job %s of `%s` for the tenant %s cannot be worked out",
            *self.job_log_arguments,
        )

    def log_failed_yield(self) -> None:
        """Log the error of the write of a yield that is being handled."""
        logger.exception(
            "The yield of the submitted job %s of `%s` for the tenant %s could not be written", *self.job_log_arguments
        )

    def log_failed_ending(self) -> None:
        """Log the error of the write of an ending that is being handled."""
        logger.exception(
            "The ending of the submitted job %s of `%s` for the tenant %s could not be written",
            *self.job_log_arguments,
        )

    def log_failed_write_before_lost_permit(self, error: BaseException | None) -> None:
        """Log the error of a write that no yield and no ending can report, since the permit is lost too.

        Args:
            error: The error.
        """
        logger.error(
            "A write of the submitted job %s of `%s` for the tenant %s had failed before the permit was lost",
            *self.job_log_arguments,
            exc_info=error,
        )

    def log_error_of_committed_write(self, error: Exception) -> None:
        """Log the error of a write with a commit step that was committed all the same.

        Args:
            error: The error.
        """
        logger.warning(
            "The submitted job %s of `%s` for the tenant %s goes on after an error in a write with a commit step, since"
            " the write was committed",
            *self.job_log_arguments,
            exc_info=error,
        )

    def log_unknown_result_of_write(self) -> None:
        """Log the error that is being handled, which kept the run from reading whether a write was committed."""
        logger.exception(
            "The submitted job %s of `%s` for the tenant %s stops, since it could not be read whether a write with a"
            " commit step was committed",
            *self.job_log_arguments,
        )
