"""The values of a submit, and of a submitted job that is read.

A later release may add members to `JobStatus`, `PendingReason`, `EndCause` and `LimitName`, so a host app (the app that
uses this package; not a server) handles an unknown value of these with a fallback branch.

Docs: architecture/jobs/submit.md#the-answers
Docs: architecture/jobs/job-record.md
Docs: architecture/jobs/observability.md
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import ClassVar
from uuid import UUID

from ._internal.argument_types import check_argument_type
from .errors import CallOutcome


class JobStatus(StrEnum):
    """The status of a submitted job.

    One with a terminal status has ended and never changes again.
    """

    # Written by this release, in the order of docs/architecture/jobs/job-record.md
    PENDING = "pending"
    """It waits for its first start, or to go on."""

    RUNNING = "running"
    """A worker runs its job iterations."""

    SUCCEEDED = "succeeded"
    """Terminal: its last job iteration finished."""

    FAILED = "failed"
    """Terminal: it ended without finishing, and `SubmittedJob.ending` says why."""

    # Not written by this release, in the same order
    CANCELLED = "cancelled"
    """Terminal: it was cancelled or superseded.

    Never written by this release.
    """

    REFUSED = "refused"
    """Terminal: the host app's own submit was refused.

    Never written by this release.
    """


class PendingReason(StrEnum):
    """What a pending submitted job waits for, as found last."""

    # Written by this release, in the order of docs/architecture/jobs/fairness.md
    RETRY_TIME = "retry-time"
    """The time of the next try after a failed call."""

    USAGE_GUARD = "usage-guard"
    """The usage guard, which said "not now"."""

    WORKER_SLOT = "worker-slot"
    """A free worker slot."""

    # Not written by this release, in the same order
    LOCK = "lock"
    """A lock that is not free.

    Never written by this release.
    """

    EARLIER_JOB = "earlier-job"
    """An earlier submitted job on the same target.

    Never written by this release.
    """

    PERMIT = "permit"
    """A permit, because its tenant runs as many submitted jobs as it may.

    Never written by this release.
    """

    TURN = "turn"
    """Its tenant's turn, because other tenants come first.

    Never written by this release.
    """


class EndCause(StrEnum):
    """What ended a submitted job, in the job scheduler's terms."""

    # Written by this release, in the order of docs/architecture/jobs/observability.md
    FINISHED = "finished"
    """Its last job iteration finished."""

    PERMANENT_ERROR = "permanent-error"
    """A `PermanentError` left a job iteration."""

    LIMIT = "limit"
    """It reached a limit, which `JobEnding.limit_name` names."""

    SAVED_STATE_VERSION = "saved-state-version"
    """Its state was saved with another `JobDefinition.state_version` than the current one."""

    # Not written by this release, in the same order
    PARTLY_MADE = "partly-made"
    """A change may have been only partly made.

    Never written by this release.
    """

    FAILED_INPUT = "failed-input"
    """An input of a fan-out failed.

    Never written by this release.
    """

    DEADLOCK_RULE = "deadlock-rule"
    """The wait for a lock would break the rule against deadlock.

    Never written by this release.
    """

    RETIRED_DEFINITION = "retired-definition"
    """Its job definition is retired.

    Never written by this release.
    """

    CANCELLED_BY_PERSON = "cancelled-by-person"
    """A person cancelled it.

    Never written by this release.
    """

    SUPERSEDED = "superseded"
    """A newer submitted job replaced it.

    Never written by this release.
    """

    CANCELLED_BY_HOST_APP = "cancelled-by-host-app"
    """The host app cancelled the tenant's submitted jobs.

    Never written by this release.
    """

    SUBMITTED_JOBS_LIMIT = "submitted-jobs-limit"
    """The submit was refused, because the tenant has too many pending submitted jobs.

    Never written by this release.
    """

    COST = "cost"
    """The submit was refused for its cost.

    Never written by this release.
    """


class LimitName(StrEnum):
    """The limit that ended a submitted job with the end cause `limit`."""

    # Written by this release, in the order of docs/architecture/jobs/observability.md
    TEMPORARY_ERRORS = "temporary-errors"
    """Temporary or unexpected errors in a row for one job iteration (`job_max_temporary_errors`)."""

    RUNS_WITHOUT_PROGRESS = "runs-without-progress"
    """Procrastinate jobs in a row without a finished job iteration (`job_max_runs_without_progress`)."""

    RESCUES = "rescues"
    """Rescues after a killed worker (`job_max_rescues`)."""

    RUNNING_TIME = "running-time"
    """The time in which workers ran it (`JobDefinition.running_time_limit_seconds`)."""

    WAITING_TIME = "waiting-time"
    """The time since the submit of a latency-sensitive job (`latency_sensitive_job_max_wait_seconds`)."""

    # Not written by this release, in the same order
    RATE_LIMITED_WAIT = "rate-limited-wait"
    """The total wait after rate-limited errors.

    Never written by this release.
    """

    START_OVERS = "start-overs"
    """The times that it started over.

    Never written by this release.
    """

    LONG_WAIT = "long-wait"
    """A wait without progress.

    Never written by this release.
    """


class LastErrorKind(StrEnum):
    """The kind of the last error that a submitted job met."""

    # The typed errors, in the order of docs/architecture/jobs/retries-and-limits.md
    RATE_LIMITED = "rate-limited"
    """A `RateLimitedError`."""

    TEMPORARY = "temporary"
    """A `TemporaryError`."""

    PERMANENT = "permanent"
    """A `PermanentError`."""

    # Without a typed error, in the order of docs/architecture/jobs/observability.md
    UNEXPECTED = "unexpected"
    """Any exception that is not a typed error."""

    OVERRUN = "overrun"
    """A job iteration cut at the longest job iteration time (`job_iteration_timeout_seconds`)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class LastError:
    """The last error that a submitted job met."""

    kind: LastErrorKind
    """The kind of the error."""

    outcome: CallOutcome | None
    """The outcome of a typed error, or None for `unexpected` and `overrun`."""


@dataclass(frozen=True, slots=True, kw_only=True)
class DoneWork:
    """Done work in a job definition's own units, such as records or pages.

    Making one raises `TypeError` when a count is no `int` (a `bool` is none), and `ValueError` when it is below 0 or
    above 9223372036854775807.
    """

    _LARGEST_BIGINT: ClassVar[int] = 2**63 - 1
    """The largest count that a job record holds."""

    done_count: int
    """How many units are done."""

    total_count: int | None = None
    """How many units there are, or None while the job definition does not know the total."""

    def __post_init__(self) -> None:
        """Refuse a count that the job record cannot hold."""
        check_argument_type("done_count", self.done_count, int)
        check_argument_type("total_count", self.total_count, int, allow_none=True)
        for name, count in (("done_count", self.done_count), ("total_count", self.total_count)):
            if count is not None and not 0 <= count <= self._LARGEST_BIGINT:
                raise ValueError(f"`{name}` has to be a number from 0 to {self._LARGEST_BIGINT}")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProgressSummary:
    """How far a submitted job got, without anything of the saved state."""

    finished_iterations_count: int
    """How many job iterations have finished."""

    procrastinate_jobs_count: int
    """How many Procrastinate jobs the submitted job has had so far.

    Each start and each continuation is one.
    """

    last_checkpoint_at: datetime | None
    """When the state was saved last, as an aware time, or None before the first checkpoint."""

    done_work: DoneWork | None
    """The done work that `JobDefinition.get_done_work` gave last.

    None until a job iteration's state is saved, and when the job definition reports none.
    """


@dataclass(frozen=True, slots=True, kw_only=True)
class JobEnding:
    """Why a submitted job ended, with what its end cause carries.

    A field of another end cause is None.

    In `reason` and `item_name`, U+FFFD stands for each character that PostgreSQL cannot hold.
    """

    cause: EndCause
    """What ended the submitted job."""

    reason: str | None = None
    """The reason that `Finish` gave, if any, or the reason of the permanent error.

    The first is for the end cause `finished`, the second for `permanent-error`.
    """

    details: Mapping[str, object] | None = None
    """For `finished`, the details that `Finish` gave, if any."""

    item_name: str | None = None
    """For `permanent-error`, the name of the item of the error, if it concerns one."""

    outcome: CallOutcome | None = None
    """For `permanent-error`, the outcome of the error."""

    limit_name: LimitName | None = None
    """For `limit`, which one."""

    saved_state_version: int | None = None
    """For `saved-state-version`, the stored version that the package cannot read."""

    last_error: LastError | None = None
    """For any end cause, the last error on the way, or None when the submitted job met no error."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SubmittedJob:
    """What `JobScheduler.read` and the list give of one submitted job."""

    id: UUID
    """The submitted job's ID, as `SubmitAccepted.job_id` gave it."""

    job_definition_name: str
    """The registered name of its job definition."""

    tenant: str
    """The tenant that the submit named."""

    is_watched: bool
    """Whether the publishing hook is called for its changes."""

    status: JobStatus
    """Its status."""

    progress_summary: ProgressSummary
    """How far it got."""

    pending_reason: PendingReason | None
    """What it waits for, or None when it is not pending or no reason is found yet."""

    usage_guard_reason: str | None
    """The usage guard's own code (`NotNow.reason`), only with the pending reason `usage-guard`.

    U+FFFD stands for each character that PostgreSQL cannot hold.
    """

    ending: JobEnding | None
    """Why it ended, or None without a terminal status."""


class Submitter(StrEnum):
    """Who asks for a submit."""

    PERSON = "person"
    """A person asks at that moment, such as with a click."""

    HOST_APP = "host-app"
    """No person asks at that moment, such as a submit for work that is due."""


@dataclass(frozen=True, slots=True)
class SubmitAnswer:
    """The base of the answers of a submit.

    A caller handles the subclasses that it knows, such as in a `match`. Later releases add answers, so it treats an
    unknown one as not accepted, in a last `case _`.
    """


@dataclass(frozen=True, slots=True, kw_only=True)
class SubmitAccepted(SubmitAnswer):
    """Every check passed, and the submitted job is pending."""

    job_id: UUID
    """The new submitted job's ID, with which `JobScheduler.read` finds it."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SubmitDeclined(SubmitAnswer):
    """An earlier submitted job on the same target has not ended, and nothing was changed."""

    earlier_job_id: UUID
    """The ID of that earlier submitted job."""
