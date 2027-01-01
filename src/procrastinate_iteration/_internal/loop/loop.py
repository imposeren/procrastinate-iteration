"""The loop that runs the job iterations of a submitted job in one Procrastinate job.

Docs: architecture/jobs/loop.md
Docs: architecture/jobs/releases.md#the-saved-states-version
Docs: architecture/jobs/releases.md#changing-a-saved-state
Docs: architecture/jobs/retries-and-limits.md#one-retry-mechanism
Docs: architecture/jobs/retries-and-limits.md#limits-on-a-submitted-job
Docs: architecture/jobs/observability.md#progress
Docs: architecture/jobs/observability.md#logs
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from time import monotonic
from typing import Any, assert_never
from uuid import UUID

from procrastinate_iteration._internal.dispatch.dispatcher import Dispatcher
from procrastinate_iteration._internal.host_app_calls.change_publisher import ChangePublisher, PublishingHookError
from procrastinate_iteration._internal.host_app_calls.host_code import CommitStepCall, HostCodeOverrunError
from procrastinate_iteration._internal.host_app_calls.usage_guard_calls import UsageGuardWait
from procrastinate_iteration._internal.job_definitions.registry import JobDefinitionRegistry, RegisteredJobDefinition
from procrastinate_iteration._internal.logger_name import LOGGER_NAME
from procrastinate_iteration._internal.procrastinate_app import ProcrastinateJobWriter
from procrastinate_iteration._internal.retries import RetryDelays
from procrastinate_iteration._internal.storage.database import JobDatabase
from procrastinate_iteration._internal.storage.state_fields import check_unknown_fields_kept
from procrastinate_iteration._internal.storage.stored_models import (
    dump_details,
    dump_model,
    hide_refused_values,
    restore_model,
)
from procrastinate_iteration._internal.storage.stored_texts import make_storable_text
from procrastinate_iteration.definitions import (
    CommitStep,
    Continue,
    Finish,
    InputModel,
    JobDefinition,
    StateModel,
)
from procrastinate_iteration.errors import PermanentError, RateLimitedError, SetupError
from procrastinate_iteration.job_context import open_running_job_context
from procrastinate_iteration.settings import JobSchedulerSettings
from procrastinate_iteration.submitted_jobs import DoneWork, EndCause, JobEnding, LastError, LastErrorKind, LimitName
from procrastinate_iteration.usage_guard import UsageGuard

from .cut_usage_guard_calls import CutUsageGuardCalls
from .iteration_runner import JobIterationRunner
from .run_failures import RunFailure
from .run_log import RunLog
from .run_writes import RunProgress, RunWriter, SavedState, StartedRun

logger = logging.getLogger(LOGGER_NAME)


@dataclass(frozen=True, slots=True, kw_only=True)
class FinishedIteration:
    """A job iteration that returned its next state, with what the loop goes back to when its commit step fails."""

    commit_step_call: CommitStepCall | None
    """The commit step's call, if the result has a commit step.

    With one, the job iteration is finished only once the step's transaction is committed.
    """

    # The values from before the job iteration
    earlier_state: StateModel
    earlier_finished_iterations_count: int
    earlier_temporary_errors_count: int


class JobRunner:
    """Runs the Procrastinate jobs of submitted jobs, several at the same time."""

    def __init__(
        self,
        *,
        registry: JobDefinitionRegistry,
        job_database: JobDatabase,
        dispatcher: Dispatcher,
        usage_guard: UsageGuard[Any],
        settings: JobSchedulerSettings,
        job_writer: ProcrastinateJobWriter,
        change_publisher: ChangePublisher,
    ) -> None:
        """Take what the loop needs of the job scheduler.

        Args:
            registry: The registered job definitions.
            job_database: Opens the transactions of the loop's writes.
            dispatcher: Runs for the tenant after a yield.
            usage_guard: Says whether the calls of a job iteration may go out, and is told of them.
            settings: The settings, for the time of a job iteration, the checkpoints, the retries and the limits.
            job_writer: Defers the wake-ups of the yields.
            change_publisher: Tells the host app of the writes of a watched submitted job.
        """
        self.registry = registry
        self.dispatcher = dispatcher
        self.usage_guard = usage_guard
        self.settings = settings
        self.run_writer = RunWriter(job_database, job_writer, change_publisher)
        # A cut call may end after its run.
        self.cut_usage_guard_calls = CutUsageGuardCalls()

    async def run(self, job_id: UUID, *, procrastinate_job_id: int, should_stop: Callable[[], bool]) -> None:
        """Run a submitted job in its Procrastinate job until it yields or ends.

        Without a permit for this Procrastinate job, it changes nothing. A cancellation from outside passes through,
        and nothing is written for it. When it comes during a job iteration, the usage guard still hears of the calls.

        An error of the publishing hook at the begin is handled like an unexpected error of a job iteration.

        Args:
            job_id: The submitted job's ID.
            procrastinate_job_id: The ID of the Procrastinate job that runs it.
            should_stop: Says whether the worker is told to stop. It is asked after each job iteration.

        Raises:
            Exception: The begin, or the write of a yield or an ending, failed, such as with a database error. Or it
                could not be read whether a write with a commit step was committed. The recovery task repairs the
                submitted job.
        """
        started_at_s = monotonic()
        has_yielded = False
        with open_running_job_context() as set_context:
            started_run = await self.run_writer.write_begin(
                job_id,
                procrastinate_job_id=procrastinate_job_id,
                registry=self.registry,
                set_context=set_context,
            )
            if started_run is None:
                logger.info(
                    "The Procrastinate job %s ends without doing anything, since it has no permit for the submitted"
                    " job %s",
                    procrastinate_job_id,
                    job_id,
                )
                return
            run_log = RunLog(started_run)
            if started_run.registered_definition is None:
                run_log.log_unknown_definition()
            elif started_run.ending is not None:
                run_log.log_ending(started_run.ending, progress=started_run.progress)
            else:
                if started_run.procrastinate_jobs_count == 1:
                    run_log.log_start()
                has_yielded = await JobRun(
                    started_run,
                    started_run.registered_definition,
                    run_writer=self.run_writer,
                    usage_guard=self.usage_guard,
                    settings=self.settings,
                    run_log=run_log,
                    cut_usage_guard_calls=self.cut_usage_guard_calls,
                    should_stop=should_stop,
                    started_at_s=started_at_s,
                ).run()
        # The dispatcher works for every submitted job of the tenant, so its lines have no context of this one.
        if has_yielded:
            await self.dispatcher.run_and_log_error(started_run.tenant, occasion="yield")


class JobRun:
    """One run of the loop, with its counters in memory.

    Only the holder of the permit writes them.
    """

    # Set once the stored values are read
    job_input: InputModel
    state: StateModel
    """The state after the last finished job iteration."""

    def __init__(
        self,
        started_run: StartedRun,
        registered_definition: RegisteredJobDefinition,
        *,
        run_writer: RunWriter,
        usage_guard: UsageGuard[Any],
        settings: JobSchedulerSettings,
        run_log: RunLog,
        cut_usage_guard_calls: CutUsageGuardCalls,
        should_stop: Callable[[], bool],
        started_at_s: float,
    ) -> None:
        """Begin with what the job record holds."""
        self.started_run = started_run
        self.registered_definition = registered_definition
        self.run_writer = run_writer
        self.usage_guard = usage_guard
        self.settings = settings
        self.retry_delays = RetryDelays(settings)
        self.run_log = run_log
        self.cut_usage_guard_calls = cut_usage_guard_calls
        self.should_stop = should_stop

        # What was saved last, and when by the worker's own clock
        self.saved_at_s = started_at_s
        self.saved_progress = started_run.progress

        # What the next write saves
        self.external_calls_count = started_run.progress.external_calls_count
        self.finished_iterations_count = started_run.progress.saved_state.finished_iterations_count
        self.last_error = started_run.progress.last_error
        self.temporary_errors_count = started_run.progress.temporary_errors_count

    @property
    def definition(self) -> JobDefinition[Any, Any]:
        """The job definition of the submitted job."""
        return self.registered_definition.definition

    @property
    def last_saved_state(self) -> SavedState:
        """The state that was saved last."""
        return self.saved_progress.saved_state

    async def run(self) -> bool:
        """Run job iterations until the submitted job yields or ends, and return whether it has yielded."""
        if self.started_run.hook_error is not None:
            return await self.handle_failure(
                RunFailure.make_unexpected(self.started_run.hook_error, is_logged=True), self.last_saved_state
            )
        try:
            with hide_refused_values():
                self.job_input = restore_model(self.registered_definition.input_model, self.started_run.stored_input)
                self.state = restore_model(self.registered_definition.state_model, self.last_saved_state.stored_values)
        except Exception as error:  # noqa: BLE001 - a validator of the host app may raise anything
            return await self.handle_failure(RunFailure.make_unexpected(error), self.last_saved_state)

        iteration_runner = JobIterationRunner(
            self.started_run,
            self.definition,
            self.job_input,
            usage_guard=self.usage_guard,
            settings=self.settings,
            run_log=self.run_log,
            cut_usage_guard_calls=self.cut_usage_guard_calls,
        )
        while True:
            outcome = await iteration_runner.run(self.state)
            self.external_calls_count += outcome.calls_count
            result = outcome.result
            if not isinstance(result, Continue):
                return await self.yield_or_end(result)
            finished_iteration = self.count_finished_iteration(result.state, result.commit_step)
            # A commit step is committed together with the state after its job iteration, so it needs a checkpoint at
            # once. Without one, a stop makes a checkpoint a needless second write: the yield below saves the state.
            if finished_iteration.commit_step_call is not None or (self.is_checkpoint_due() and not self.should_stop()):
                has_yielded = await self.pass_checkpoint(finished_iteration)
                if has_yielded is not None:
                    return has_yielded
            if self.should_stop():
                return await self.yield_after_stop()

    async def pass_checkpoint(self, finished_iteration: FinishedIteration) -> bool | None:
        """Make a checkpoint, with the commit step of the last job iteration in it.

        Return None when the loop goes on, and otherwise whether the submitted job has yielded. At the running time
        limit, the ending takes the place of the checkpoint.
        """
        try:
            stored_state, restored_state = self.dump_and_restore_state(self.state)
        except Exception as error:  # noqa: BLE001 - from the host app's models
            return await self.handle_failed_commit(error, finished_iteration)
        made_at_s = monotonic()
        if self.compute_running_time(made_at_s) >= self.definition.running_time_limit_seconds:
            return await self.end_after_iteration(
                JobEnding(cause=EndCause.LIMIT, limit_name=LimitName.RUNNING_TIME),
                self.make_progress(
                    self.make_saved_state_with_fallback_done_work(stored_state, restored_state), end_s=made_at_s
                ),
                finished_iteration,
            )
        try:
            saved_state = SavedState(
                stored_values=stored_state,
                finished_iterations_count=self.finished_iterations_count,
                done_work=self.work_out_done_work(restored_state),
            )
            progress = self.make_progress(saved_state, end_s=made_at_s)
        except Exception as error:  # noqa: BLE001 - from the host app's models
            return await self.handle_failed_commit(error, finished_iteration)
        commit_step_call = finished_iteration.commit_step_call
        try:
            has_permit = await self.run_writer.write_checkpoint(
                self.started_run, progress, commit_step=commit_step_call
            )
        except Exception as error:  # noqa: BLE001 - from the host app's code or the database
            if not await self.was_committed(
                error, commit_step_call, lambda: self.run_writer.has_saved_checkpoint(self.started_run, progress)
            ):
                return await self.handle_failed_commit(error, finished_iteration)
            has_permit = True
        if not has_permit:
            self.run_log.log_lost_permit()
            return False
        self.state = restored_state
        self.saved_progress = progress
        self.saved_at_s = made_at_s
        return None

    async def end_after_iteration(
        self, ending: JobEnding, progress: RunProgress, finished_iteration: FinishedIteration
    ) -> bool:
        """End the submitted job after a job iteration, with its commit step in the transaction of the ending.

        Return whether it has yielded instead, since the commit step failed or its transaction did not commit.
        """
        commit_step_call = finished_iteration.commit_step_call
        if commit_step_call is None:
            await self.write_ending(ending, progress, unexpected_error=None)
            return False
        ending = self.make_storable_ending(ending)
        try:
            has_permit = await self.run_writer.write_ending(
                self.started_run, progress, ending, commit_step=commit_step_call
            )
        except Exception as error:  # noqa: BLE001 - from the host app's code or the database
            if not await self.was_committed(
                error, commit_step_call, lambda: self.run_writer.has_saved_ending(self.started_run, ending)
            ):
                return await self.handle_failed_commit(error, finished_iteration)
            has_permit = True
        self.log_write_of_ending(ending, progress, has_permit=has_permit, unexpected_error=None)
        return False

    async def was_committed(
        self, error: Exception, commit_step_call: CommitStepCall | None, read_result: Callable[[], Awaitable[bool]]
    ) -> bool:
        """Return whether a write was committed although it raised an error, such as when the connection broke then.

        An error of the read that finds it out is logged and raised, and the caller lets it through: nothing may be
        written then.
        """
        # An error of the commit step or of the publishing hook has rolled the write back. For any other error the
        # database is asked, since a commit step must not run again after its writes were saved. A checkpoint without a
        # step needs no such answer: the yield that follows writes every value again.
        if commit_step_call is None or commit_step_call.error is not None or isinstance(error, PublishingHookError):
            return False
        try:
            was_committed = await read_result()
        except Exception:
            self.run_log.log_unknown_result_of_write()
            raise
        if was_committed:
            self.run_log.log_error_of_committed_write(error)
        return was_committed

    async def handle_failed_commit(self, error: Exception, finished_iteration: FinishedIteration) -> bool:
        """Handle an error that kept a state from being saved, and return whether the submitted job yielded.

        A job iteration with a commit step has then failed, so the state from before it is saved. An error of its step
        counts as one that the job iteration raised.
        """
        commit_step_call = finished_iteration.commit_step_call
        if commit_step_call is not None:
            self.state = finished_iteration.earlier_state
            self.finished_iterations_count = finished_iteration.earlier_finished_iterations_count
            self.temporary_errors_count = finished_iteration.earlier_temporary_errors_count
        if commit_step_call is not None and commit_step_call.error is not None:
            if isinstance(commit_step_call.error, HostCodeOverrunError):
                self.run_log.log_overrun("commit step", timeout_seconds=self.settings.job_iteration_timeout_seconds)
                failure = RunFailure.make_overrun(commit_step_call.error)
            else:
                failure = RunFailure.from_job_iteration_error(commit_step_call.error)
        elif isinstance(error, PublishingHookError):
            failure = RunFailure.make_unexpected(error.hook_error, is_logged=True)
        else:
            failure = replace(RunFailure.make_unexpected(error), has_prevented_save=True)
        return await self.handle_failure(failure, self.make_last_storable_state())

    async def yield_or_end(self, result: Finish[Any] | UsageGuardWait | RunFailure) -> bool:
        """Do what follows when no next job iteration runs now, and return whether the submitted job has yielded."""
        match result:
            case Finish():
                return await self.finish(result)
            case UsageGuardWait():
                return await self.yield_after_not_now(result)
            case RunFailure():
                return await self.handle_failure(result, self.make_last_storable_state())
            case _:
                assert_never(result)

    def count_finished_iteration(self, next_state: StateModel, commit_step: CommitStep | None) -> FinishedIteration:
        """Take over the state of a finished job iteration, and return what is needed to run its commit step."""
        finished_iteration = FinishedIteration(
            commit_step_call=None
            if commit_step is None
            else CommitStepCall(commit_step, timeout_seconds=self.settings.job_iteration_timeout_seconds),
            earlier_state=self.state,
            earlier_finished_iterations_count=self.finished_iterations_count,
            earlier_temporary_errors_count=self.temporary_errors_count,
        )
        self.state = next_state
        self.finished_iterations_count += 1
        self.temporary_errors_count = 0
        return finished_iteration

    def is_checkpoint_due(self) -> bool:
        """Return whether enough job iterations or enough time have passed since the last checkpoint."""
        return (
            self.finished_iterations_count - self.last_saved_state.finished_iterations_count
            >= self.settings.job_checkpoint_iterations
            or monotonic() - self.saved_at_s >= self.settings.job_checkpoint_seconds
        )

    def compute_running_time(self, end_s: float) -> float:
        """Return for how many seconds workers have run the submitted job up to a time of the worker's clock."""
        return self.saved_progress.running_time_seconds + end_s - self.saved_at_s

    async def finish(self, result: Finish[Any]) -> bool:
        """End the submitted job after its last job iteration, and return whether it has yielded instead.

        That job iteration has failed when its result cannot be stored, and its commit step does not run then.
        """
        try:
            stored_details = None if result.details is None else dump_details(result.details)
            stored_state, restored_state = self.dump_and_restore_state(result.state)
        except Exception as error:  # noqa: BLE001 - from the host app's models and values
            return await self.handle_failure(RunFailure.make_unexpected(error), self.make_last_storable_state())
        finished_iteration = self.count_finished_iteration(restored_state, result.commit_step)
        return await self.end_after_iteration(
            JobEnding(cause=EndCause.FINISHED, reason=result.reason, details=stored_details),
            self.make_progress(self.make_saved_state_with_fallback_done_work(stored_state, restored_state)),
            finished_iteration,
        )

    async def yield_after_stop(self) -> bool:
        """Yield without a wait, and return whether the permit was still there."""
        try:
            saved_state = self.make_current_saved_state()
        except Exception as error:  # noqa: BLE001 - from the host app's models
            return await self.handle_failure(RunFailure.make_unexpected(error), self.go_back_to_last_saved_state())
        if not await self.write_yield(self.make_progress(saved_state), wait=None):
            return False
        self.run_log.log_yield_after_stop()
        return True

    async def yield_after_not_now(self, wait: UsageGuardWait) -> bool:
        """Yield until the usage guard is asked again, and return whether the permit was still there."""
        try:
            saved_state = self.make_current_saved_state()
        except Exception as error:  # noqa: BLE001 - from the host app's models
            return await self.handle_failure(RunFailure.make_unexpected(error), self.go_back_to_last_saved_state())
        # A low budget is not held against the submitted job.
        if not await self.write_yield(self.make_progress(saved_state, should_count_run=False), wait=wait):
            return False
        self.run_log.log_yield_after_not_now(wait.usage_guard_reason)
        return True

    async def handle_failure(self, failure: RunFailure, saved_state: SavedState) -> bool:
        """End the submitted job after a permanent error or at a limit, or yield until the next try.

        Return whether it yielded.
        """
        self.last_error = failure.last_error
        match failure:
            case RunFailure(last_error=LastError(kind=LastErrorKind.PERMANENT), error=PermanentError() as error):
                await self.write_ending(
                    JobEnding(
                        cause=EndCause.PERMANENT_ERROR,
                        reason=error.reason,
                        item_name=error.item_name,
                        outcome=error.outcome,
                    ),
                    self.make_progress(saved_state),
                    unexpected_error=failure.unexpected_error,
                )
                return False
            case RunFailure(last_error=LastError(kind=LastErrorKind.RATE_LIMITED), error=RateLimitedError() as error):
                progress = self.make_progress(saved_state)
                delay = self.retry_delays.compute_rate_limited_delay(
                    error, runs_without_progress_count=progress.runs_without_progress_count
                )
            case RunFailure(counts_as_temporary_error=True):
                self.temporary_errors_count += 1
                progress = self.make_progress(saved_state)
                delay = self.retry_delays.compute_retry_delay(failures_in_a_row_count=self.temporary_errors_count)
            case _:
                raise AssertionError("The loop does not know this kind of failure", failure.last_error.kind)
        reached_limit_name = self.determine_reached_limit_name(failure, progress)
        if reached_limit_name is not None:
            has_permit = await self.write_ending(
                JobEnding(cause=EndCause.LIMIT, limit_name=reached_limit_name),
                progress,
                unexpected_error=failure.unexpected_error,
            )
        else:
            has_permit = await self.write_yield(progress, wait=delay)
        if not has_permit and failure.has_prevented_save:
            self.run_log.log_failed_write_before_lost_permit(failure.error)
        if not has_permit or reached_limit_name is not None:
            return False
        self.run_log.log_yield_after_failure(failure, delay)
        return True

    def determine_reached_limit_name(self, failure: RunFailure, progress: RunProgress) -> LimitName | None:
        """Return the name of the limit that this failure has reached, or None.

        When it has reached both, temporary errors come first, since the docs set that order.

        Docs: architecture/jobs/retries-and-limits.md#limits-on-a-submitted-job
        """
        if (
            # Another error, such as a rate-limited one, does not end what an earlier error did not end.
            failure.counts_as_temporary_error
            and progress.temporary_errors_count >= self.settings.job_max_temporary_errors
        ):
            return LimitName.TEMPORARY_ERRORS
        if progress.runs_without_progress_count >= self.settings.job_max_runs_without_progress:
            return LimitName.RUNS_WITHOUT_PROGRESS
        return None

    async def write_yield(self, progress: RunProgress, *, wait: timedelta | UsageGuardWait | None) -> bool:
        """Write a yield, and return whether the permit was still there.

        A failed write is logged and raised.
        """
        try:
            has_permit = await self.run_writer.write_yield(self.started_run, progress, wait=wait)
        except Exception:
            self.run_log.log_failed_yield()
            raise
        if not has_permit:
            self.run_log.log_lost_permit()
        return has_permit

    async def write_ending(
        self, ending: JobEnding, progress: RunProgress, *, unexpected_error: BaseException | None
    ) -> bool:
        """Write an ending without a commit step and log it, and return whether the permit was still there.

        A failed write is logged and raised.
        """
        try:
            ending = self.make_storable_ending(ending)
            has_permit = await self.run_writer.write_ending(self.started_run, progress, ending, commit_step=None)
        except Exception:
            self.run_log.log_failed_ending()
            raise
        self.log_write_of_ending(ending, progress, has_permit=has_permit, unexpected_error=unexpected_error)
        return has_permit

    def log_write_of_ending(
        self, ending: JobEnding, progress: RunProgress, *, has_permit: bool, unexpected_error: BaseException | None
    ) -> None:
        """Log an ending, or that the permit was lost before it could be written."""
        if has_permit:
            self.run_log.log_ending(ending, progress=progress, unexpected_error=unexpected_error)
        else:
            self.run_log.log_lost_permit()

    def make_last_storable_state(self) -> SavedState:
        """Store the state after the last finished job iteration, or go back to the state that was saved last."""
        try:
            return self.make_current_saved_state()
        except Exception:  # noqa: BLE001 - from the host app's models
            self.run_log.log_unstorable_state()
            return self.go_back_to_last_saved_state()

    def make_current_saved_state(self) -> SavedState:
        """Store the state after the last finished job iteration, if it is not saved yet.

        Raise when it cannot be stored.
        """
        if self.finished_iterations_count == self.last_saved_state.finished_iterations_count:
            return self.last_saved_state
        return self.make_saved_state_with_fallback_done_work(*self.dump_and_restore_state(self.state))

    def go_back_to_last_saved_state(self) -> SavedState:
        """Return the state that was saved last, and count the job iterations after it as not finished.

        So the count of errors goes on from the one that was saved with the state.
        """
        self.temporary_errors_count = self.saved_progress.temporary_errors_count
        return self.last_saved_state

    def make_saved_state_with_fallback_done_work(
        self, stored_state: Mapping[str, object], restored_state: StateModel
    ) -> SavedState:
        """Make the saved state of a yield or an ending.

        After an error of the done work, its last value stays.
        """
        try:
            done_work = self.work_out_done_work(restored_state)
        except Exception:  # noqa: BLE001 - from the host app's models
            self.run_log.log_done_work_error()
            done_work = self.last_saved_state.done_work
        return SavedState(
            stored_values=stored_state,
            finished_iterations_count=self.finished_iterations_count,
            done_work=done_work,
        )

    def work_out_done_work(self, state: StateModel) -> DoneWork | None:
        """Ask the job definition for the done work of a state.

        Raise when the answer is none.
        """
        done_work = self.definition.get_done_work(state, self.job_input)
        self.check_done_work(done_work)
        return done_work

    def dump_and_restore_state(self, state: StateModel) -> tuple[Mapping[str, object], StateModel]:
        """Return the stored form of a state, and the state as it is read back.

        Raise when a value does not survive.
        """
        with hide_refused_values():
            stored_state = dump_model(state)
            restored_state = restore_model(self.registered_definition.state_model, stored_state)
        check_unknown_fields_kept(state, restored_state)
        return stored_state, restored_state

    def make_progress(
        self, saved_state: SavedState, *, end_s: float | None = None, should_count_run: bool = True
    ) -> RunProgress:
        """Return the values of the next write, with the running time up to now or up to the given time.

        A run that finished no job iteration raises the count of such runs, unless `should_count_run` is False.
        """
        first_progress = self.started_run.progress
        has_progress = saved_state.finished_iterations_count > first_progress.saved_state.finished_iterations_count
        if has_progress:
            runs_without_progress_count = 0
        else:
            runs_without_progress_count = first_progress.runs_without_progress_count + int(should_count_run)
        return replace(
            self.saved_progress,
            saved_state=saved_state,
            external_calls_count=self.external_calls_count,
            temporary_errors_count=self.temporary_errors_count,
            runs_without_progress_count=runs_without_progress_count,
            running_time_seconds=self.compute_running_time(monotonic() if end_s is None else end_s),
            last_error=self.last_error,
        )

    @staticmethod
    def check_done_work(done_work: object) -> None:
        """Raise when a job definition gave something else than done work."""
        if done_work is not None and not isinstance(done_work, DoneWork):
            raise SetupError(
                "`get_done_work` has to return a `DoneWork` or None",
                details=f"it returned a `{type(done_work).__name__}`",
            )

    @staticmethod
    def make_storable_ending(ending: JobEnding) -> JobEnding:
        """Return the ending with texts that PostgreSQL can hold."""
        return replace(ending, reason=make_storable_text(ending.reason), item_name=make_storable_text(ending.item_name))
