"""The runner of job iterations, with their time limit and their calls to the usage guard.

Docs: architecture/jobs/loop.md#a-job-iteration
Docs: architecture/usage-guard.md#reservations
Docs: architecture/usage-guard.md#errors-of-a-usage-guard
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from time import monotonic
from typing import Any, ClassVar, Literal, assert_never

from procrastinate_iteration._internal.host_app_calls.cancellations import (
    count_cancellations,
    is_cancelled_since,
    raise_if_cancelled_since,
)
from procrastinate_iteration._internal.host_app_calls.usage_guard_calls import (
    UsageGuardWait,
    call_usage_guard,
    call_usage_guard_in_own_task,
    make_caller,
)
from procrastinate_iteration._internal.storage.state_fields import check_unknown_fields_kept
from procrastinate_iteration.definitions import (
    Continue,
    Finish,
    InputModel,
    JobDefinition,
    JobIteration,
    JobIterationContext,
    StateModel,
)
from procrastinate_iteration.errors import SetupError
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.usage_guard import Caller, NotNow, RecordedCall, Reserved, UsageGuard, UsageItem

from .call_recording import JobIterationCallRecorder
from .cut_usage_guard_calls import CutUsageGuardCalls
from .run_failures import RunFailure
from .run_log import RunLog
from .run_writes import StartedRun


@dataclass(frozen=True, slots=True, kw_only=True)
class IterationOutcome:
    """What came of a job iteration."""

    result: Continue[Any] | Finish[Any] | UsageGuardWait | RunFailure
    """Its result, or why it did not run or has failed."""

    calls_count: int = 0
    """The recorded calls to external services, also of a job iteration that failed."""


class JobIterationRunner:
    """Runs the job iterations of one run."""

    USAGE_GUARD_TIME_AFTER_CANCELLATION_S: ClassVar[float] = 3
    """How long the usage guard may take to hear of the calls after a cancellation from outside.

    The worker that aborts the run at the end of its graceful timeout waits for it meanwhile.
    """

    def __init__(
        self,
        started_run: StartedRun,
        definition: JobDefinition[Any, Any],
        job_input: InputModel,
        *,
        usage_guard: UsageGuard[Any],
        settings: JobSchedulerSettings,
        run_log: RunLog,
        cut_usage_guard_calls: CutUsageGuardCalls,
    ) -> None:
        """Take what stays the same between the job iterations of a run.

        The run's own task makes the runner.

        Args:
            started_run: The run.
            definition: The job definition of the submitted job.
            job_input: Its input.
            usage_guard: Says whether the calls of a job iteration may go out, and is told of them.
            settings: The settings, for the longest times of a job iteration and of a call of the usage guard.
            run_log: Writes the log lines.
            cut_usage_guard_calls: Holds the calls that the run does not wait for.
        """
        self.started_run = started_run
        self.definition = definition
        self.job_input = job_input
        self.usage_guard = usage_guard
        self.settings = settings
        self.run_log = run_log
        self.cut_usage_guard_calls = cut_usage_guard_calls
        # From before the first job iteration. The run may start in a task that has caught a cancellation.
        self.earlier_cancellations_count = count_cancellations()

    @property
    def caller(self) -> Caller:
        """Who calls the usage guard."""
        return make_caller(self.started_run.job_id, self.started_run.kind)

    async def run(self, state: StateModel) -> IterationOutcome:
        """Run the next job iteration if the usage guard lets it, and check its result.

        The usage guard then hears of the calls. A cancellation from outside passes through, whatever the host app's
        code made of it.

        Args:
            state: The state after the last finished job iteration.

        Returns:
            The result with the number of calls.
        """
        try:
            job_iteration = self.definition.pick_iteration(state, self.job_input)
            usage_items = self.definition.get_iteration_usage_items(state, self.job_input)
            answer = await self.reserve(usage_items) if usage_items else None
        except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001 - the host app's code may raise anything
            raise_if_cancelled_since(self.earlier_cancellations_count)
            return IterationOutcome(result=RunFailure.make_unexpected(error))
        raise_if_cancelled_since(self.earlier_cancellations_count)
        if isinstance(answer, (UsageGuardWait, RunFailure)):
            return IterationOutcome(result=answer)

        timeout = asyncio.timeout(self.settings.job_iteration_timeout_seconds)
        call_recorder = JobIterationCallRecorder(timeout)
        result = await self.call_job_iteration(job_iteration, state, call_recorder, timeout)
        calls = call_recorder.calls
        await self.account_for_calls(answer, calls, has_failed=isinstance(result, RunFailure))
        raise_if_cancelled_since(self.earlier_cancellations_count)
        if isinstance(result, RunFailure):
            return IterationOutcome(result=result, calls_count=len(calls))

        try:
            self.check_result(result)
            check_unknown_fields_kept(state, result.state)
        except Exception as error:  # noqa: BLE001 - the state may be of any type
            result = RunFailure.make_unexpected(error)
        return IterationOutcome(result=result, calls_count=len(calls))

    async def reserve(self, usage_items: Sequence[UsageItem]) -> Reserved[Any] | UsageGuardWait | RunFailure:
        """Ask the usage guard whether the calls of the next job iteration may go out, and log its error.

        The job iteration does not run after a cancellation from outside. A reservation that comes all the same is
        settled without calls, and the caller lets the cancellation through.
        """
        try:
            answer = await call_usage_guard(
                lambda: self.usage_guard.reserve(self.started_run.tenant, self.caller, usage_items),
                timeout_seconds=self.settings.usage_guard_timeout_seconds,
            )
            match answer:
                case Reserved():
                    reserved_answer = answer
                case NotNow():
                    return UsageGuardWait.from_not_now(answer)
                case _:
                    assert_never(answer)
        except Exception as error:  # noqa: BLE001 - a usage guard may raise anything
            self.run_log.log_usage_guard_error("reserve")
            return RunFailure.make_unexpected(error, is_logged=True)
        if is_cancelled_since(self.earlier_cancellations_count):
            await self.tell_usage_guard("settle", lambda: self.usage_guard.settle(reserved_answer.reservation, ()))
        return reserved_answer

    async def call_job_iteration(
        self,
        job_iteration: JobIteration[Any, Any],
        state: StateModel,
        call_recorder: JobIterationCallRecorder,
        timeout: asyncio.Timeout,
    ) -> Continue[Any] | Finish[Any] | RunFailure:
        """Run a job iteration within its longest time.

        The caller looks for a cancellation from outside.
        """
        try:
            async with timeout:
                result = await job_iteration(
                    state,
                    JobIterationContext(
                        tenant=self.started_run.tenant, job_input=self.job_input, call_recorder=call_recorder
                    ),
                )
        except asyncio.CancelledError as error:
            # From outside, or something that the job iteration waited for was cancelled, such as a task of its own.
            return RunFailure.make_unexpected(error)
        except Exception as error:  # noqa: BLE001 - a job iteration may raise anything
            # Whatever a job iteration made of the cut, it went over its time.
            return (
                self.log_and_make_overrun_failure(error)
                if timeout.expired()
                else RunFailure.from_job_iteration_error(error)
            )
        return self.log_and_make_overrun_failure(None) if timeout.expired() else result

    async def account_for_calls(
        self, reserved_answer: Reserved[Any] | None, calls: Sequence[RecordedCall], *, has_failed: bool
    ) -> None:
        """Settle the reservation of a job iteration, or report the calls of one without usage items."""
        if reserved_answer is not None:
            # A job iteration that failed before it noted a call may have used something all the same.
            settled_calls = None if has_failed and not calls else calls
            await self.tell_usage_guard(
                "settle", lambda: self.usage_guard.settle(reserved_answer.reservation, settled_calls)
            )
        elif calls:
            await self.tell_usage_guard(
                "report", lambda: self.usage_guard.report(self.started_run.tenant, self.caller, calls)
            )

    async def tell_usage_guard(
        self, operation_name: Literal["settle", "report"], call_operation: Callable[[], Awaitable[object]]
    ) -> None:
        """Call `settle` or `report`, and log its error.

        A cancellation from outside is not raised here, so the caller lets it through afterwards. The call may take
        `USAGE_GUARD_TIME_AFTER_CANCELLATION_S` at most after it. One that is cut then is left to `CutUsageGuardCalls`.
        """
        # In a task of its own, which a cancellation of the current task does not cut
        operation = asyncio.create_task(
            call_usage_guard_in_own_task(call_operation, timeout_seconds=self.settings.usage_guard_timeout_seconds)
        )
        deadline_s: float | None = None
        while not operation.done():
            if deadline_s is None and is_cancelled_since(self.earlier_cancellations_count):
                deadline_s = monotonic() + self.USAGE_GUARD_TIME_AFTER_CANCELLATION_S
            remaining_s = None if deadline_s is None else deadline_s - monotonic()
            if remaining_s is not None and remaining_s <= 0:
                operation.cancel()
                self.run_log.log_cut_of_usage_guard(operation_name)
                self.cut_usage_guard_calls.keep(
                    operation, log_error=partial(self.run_log.log_late_usage_guard_error, operation_name)
                )
                return
            try:
                await asyncio.wait([operation], timeout=remaining_s)
            except asyncio.CancelledError:
                # The next pass gives the operation its last seconds.
                continue
        try:
            operation.result()
        except Exception:  # noqa: BLE001 - a usage guard may raise anything
            self.run_log.log_usage_guard_error(operation_name)

    def log_and_make_overrun_failure(self, error: Exception | None) -> RunFailure:
        """Log the cut of a job iteration, and return it as a failure."""
        self.run_log.log_overrun("job iteration", timeout_seconds=self.settings.job_iteration_timeout_seconds)
        return RunFailure.make_overrun(error)

    @staticmethod
    def check_result(result: object) -> None:
        """Raise when a job iteration returned something else than its two results."""
        if not isinstance(result, (Continue, Finish)):
            raise SetupError(
                "A job iteration has to return `Continue` or `Finish`", details=f"`{type(result).__name__}`"
            )
