"""The settings of a job scheduler.

Docs: architecture/setup.md#settings-and-limits
"""

from datetime import UTC, datetime
from typing import ClassVar, Self

from croniter import CroniterBadDateError, CroniterError, croniter
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ._internal.queues import DEFAULT_QUEUES, SYSTEM_QUEUE
from .definitions import JobKind


class JobSchedulerSettings(BaseModel):
    """The settings of one job scheduler, each with a default.

    The package reads no environment variable: a host app (the app that uses this package; not a server) that sets a
    value from its environment passes it in here. Times are whole seconds.

    Making the object raises `pydantic.ValidationError`, whose text names the setting and leaves out its value, in these
    cases:

    - A name is unknown.
    - A number is not an `int` (`30.0`, `"30"` and `True` are refused), or is below its lowest value.
    - `job_retry_first_delay_seconds` is above `job_retry_max_delay_seconds`.
    - `recovery_batch_size` is above `recovery_max_rows_per_run`.
    - `job_iteration_timeout_seconds` is not below both `job_single_run_timeout_seconds` and
      `worker_shutdown_timeout_seconds`.
    - `served_queues` lacks `procrastinate_iteration.system`.
    - `recovery_schedule` does not have exactly five fields, is not a valid cron expression, or has no next time,
      such as `0 0 31 2 *`.

    Two checks need more than the settings, and raise `SetupError`: `JobScheduler.register` compares a job
    definition's running time limit with `latency_sensitive_job_max_wait_seconds`, and `JobScheduler.run_worker`
    compares `worker_slots` with the engine's pool.
    """

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)

    _CRON_FIELD_COUNT: ClassVar[int] = 5

    # The settings stand in the order of docs/architecture/setup.md, "Settings and limits".

    # Time limits of one run
    job_iteration_timeout_seconds: int = Field(default=30, ge=1)
    """The longest time of one job iteration, the timeouts of its calls included.

    A job iteration that runs over gets an asyncio cancellation, and is then handled like a temporary error. It is also
    the longest time of one run of a commit step and of one call of the publishing hook, each counted on its own. In a
    change by the recovery task, the hook has at most `recovery_publishing_hook_timeout_seconds`.
    """

    job_single_run_timeout_seconds: int = Field(default=120, ge=1)
    """The longest time of a run without job iterations, such as one of the recovery task.

    Each of the four parts of a run of the recovery task has a quarter of it.
    """

    # Checkpoints
    job_checkpoint_iterations: int = Field(default=10, ge=1)
    """After how many job iterations the state is saved, if `job_checkpoint_seconds` has not passed before."""

    job_checkpoint_seconds: int = Field(default=5, ge=1)
    """After how much time the state is saved, if `job_checkpoint_iterations` is not reached before."""

    # Retries
    job_retry_first_delay_seconds: int = Field(default=2, ge=0)
    """The delay after the first temporary error."""

    job_retry_delay_growth: int = Field(default=2, ge=1)
    """The factor by which the delay grows from one temporary error to the next."""

    job_retry_max_delay_seconds: int = Field(default=60, ge=0)
    """The longest delay after a temporary error, before the jitter."""

    job_retry_max_jitter_seconds: int = Field(default=1, ge=0)
    """The largest random time that is added to a delay, also to the wait after a rate-limited error."""

    # Limits that end a submitted job
    job_max_temporary_errors: int = Field(default=5, ge=1)
    """The temporary or unexpected error in a row, for the same job iteration, that ends a submitted job."""

    job_max_runs_without_progress: int = Field(default=5, ge=1)
    """The Procrastinate job in a row without a finished job iteration that ends a submitted job.

    One does not count when it ends because the usage guard says "not now", when its worker was killed, or when it was
    aborted at the end of `worker_shutdown_timeout_seconds`.
    """

    job_max_rescues: int = Field(default=3, ge=1)
    """The rescue after a killed worker that ends a submitted job."""

    latency_sensitive_job_max_wait_seconds: int = Field(default=600, ge=1)
    """How long after its submit a pending latency-sensitive job is ended.

    It also ends a submitted job that a rescue made pending again. So it stays above the running time limit of
    each latency-sensitive job definition plus 95 seconds, the time of one rescue.
    """

    # Time limits of what the package waits for
    lock_wait_timeout_seconds: int = Field(default=1, ge=1)
    """The longest wait of one statement for a lock of the database, when a dispatch or the recovery task makes it.

    A statement that waits longer fails, and the next run of the recovery task makes up for its work.
    """

    usage_guard_timeout_seconds: int = Field(default=5, ge=1)
    """The longest time of one call of the usage guard.

    One that takes longer is cut and counts as an error.
    """

    recovery_publishing_hook_timeout_seconds: int = Field(default=5, ge=1)
    """The longest time of one call of the publishing hook in a change by the recovery task.

    A shorter `job_iteration_timeout_seconds` holds there too.
    """

    # The recovery task
    recovery_schedule: str = "* * * * *"
    """When the recovery task runs, as a cron expression of five fields."""

    recovery_max_delay_seconds: int = Field(default=5, ge=0)
    """The largest random time by which a run of the recovery task starts later."""

    recovery_batch_size: int = Field(default=100, ge=1)
    """How many rows the recovery task repairs in one batch."""

    recovery_max_rows_per_run: int = Field(default=1000, ge=1)
    """How many rows one run of the recovery task repairs at most with each of its repairs.

    A row whose repair fails does not count. The next run goes on with the rest.
    """

    # Workers
    worker_shutdown_timeout_seconds: int = Field(default=40, ge=1)
    """How long a worker that is told to stop waits for its running job iterations.

    The process or container of the worker gets a longer time to stop than this.
    """

    served_queues: tuple[str, ...] = (
        DEFAULT_QUEUES[JobKind.BATCH],
        DEFAULT_QUEUES[JobKind.LATENCY_SENSITIVE],
        SYSTEM_QUEUE,
    )
    """The queues that all workers of the host app together serve.

    A list is refused, so write a tuple.

    `procrastinate_iteration.system` is the queue of the package's own work. Every job definition's queue is in here
    too.
    """

    worker_slots: int = Field(default=4, ge=1)
    """How many Procrastinate jobs a worker runs at once, which is below the size of the engine's pool.

    With one slot, a run of the recovery task or one tenant's submitted job holds up everybody else's.
    """

    worker_poll_interval_seconds: int = Field(default=1, ge=1)
    """How often a worker looks for a Procrastinate job that has become due, such as a retry.

    Keep it below `job_retry_first_delay_seconds`, since a retry starts only at the next look.
    """

    @model_validator(mode="after")
    def _check_across_fields(self) -> Self:
        """Raise one error that names every setting refused here, where a single field's limits cannot tell."""
        problems: list[str] = []
        if self.job_retry_first_delay_seconds > self.job_retry_max_delay_seconds:
            problems.append("`job_retry_first_delay_seconds` is above `job_retry_max_delay_seconds`")
        if self.recovery_batch_size > self.recovery_max_rows_per_run:
            problems.append("`recovery_batch_size` is above `recovery_max_rows_per_run`")
        if self.job_iteration_timeout_seconds >= self.job_single_run_timeout_seconds:
            problems.append("`job_iteration_timeout_seconds` is not below `job_single_run_timeout_seconds`")
        if self.job_iteration_timeout_seconds >= self.worker_shutdown_timeout_seconds:
            problems.append("`job_iteration_timeout_seconds` is not below `worker_shutdown_timeout_seconds`")
        if SYSTEM_QUEUE not in self.served_queues:
            problems.append(f"`served_queues` lacks `{SYSTEM_QUEUE}`")
        schedule_problem = self._describe_schedule_problem(self.recovery_schedule)
        if schedule_problem is not None:
            problems.append(f"`recovery_schedule` {schedule_problem}")
        if problems:
            raise ValueError(f"These settings are refused: {'; '.join(problems)}")
        return self

    @classmethod
    def _describe_schedule_problem(cls, schedule: str) -> str | None:
        """Return why Procrastinate's worker could not run on the cron expression, or None when it can."""
        # croniter also reads six and seven fields, and names such as `@hourly`.
        if len(schedule.split()) != cls._CRON_FIELD_COUNT:
            return "does not have exactly five fields"
        try:
            # Procrastinate reads the expression in the same way, with a time in UTC.
            croniter(schedule, datetime.now(UTC)).get_next()
        except CroniterBadDateError:
            return "has no next time"
        except CroniterError:
            # Without the error's own text, which repeats the value.
            return "is not a valid cron expression"
        return None
