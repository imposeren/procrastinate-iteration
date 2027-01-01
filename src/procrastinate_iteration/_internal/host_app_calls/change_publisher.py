"""Telling the host app's publishing hook of a change of a watched submitted job, in the transaction of the change.

Docs: architecture/jobs/observability.md#progress
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from procrastinate_iteration._internal.logger_name import LOGGER_NAME
from procrastinate_iteration.publishing import PublishingHook

from .host_code import HostCodeError, guard_host_code

ResultT = TypeVar("ResultT")

logger = logging.getLogger(LOGGER_NAME)


@dataclass(frozen=True, slots=True, kw_only=True)
class ChangedJob:
    """The submitted job that a write changes."""

    job_id: UUID
    """The submitted job's ID."""

    job_definition_name: str
    """The registered name of its job definition, for the log."""

    tenant: str
    """Its tenant."""

    is_watched: bool
    """Whether the publishing hook hears of it."""

    @property
    def log_arguments(self) -> tuple[object, ...]:
        """The arguments with which most log lines name it: its ID, its job definition and its tenant."""
        return self.job_id, self.job_definition_name, self.tenant


class PublishingHookError(HostCodeError):
    """The publishing hook failed in a write that was rolled back and is not made again.

    The hook's error is logged already.
    """

    hook_error: Exception
    """See `__init__`."""

    def __init__(self, *, hook_error: Exception) -> None:
        """Make the error.

        Args:
            hook_error: What the hook raised.
        """
        super().__init__("The publishing hook failed")
        self.hook_error = hook_error


@dataclass(frozen=True, slots=True, kw_only=True)
class HookFailure:
    """An error of the publishing hook, with the submitted job whose change it was told of."""

    changed_job: ChangedJob
    error: Exception


class HookAttempt:
    """Calls the publishing hook in one attempt at a write, and keeps the error if the hook raises one.

    The error that leaves the transaction does not say where it was raised, since the hook's own statements raise
    database errors too.
    """

    def __init__(self, publishing_hook: PublishingHook | None, *, timeout_seconds: float) -> None:
        """Begin an attempt in which the hook has not run yet.

        Args:
            publishing_hook: The host app's hook. None publishes nothing.
            timeout_seconds: How long one call of the hook may take.
        """
        self.publishing_hook = publishing_hook
        self.timeout_seconds = timeout_seconds
        # Set once the hook has returned without an error, after which only the commit is left
        self.published_job: ChangedJob | None = None
        self.failure: HookFailure | None = None

    @property
    def hook_error(self) -> Exception | None:
        """What the hook raised, or None when it raised nothing or was not called."""
        return None if self.failure is None else self.failure.error

    async def publish(self, session: AsyncSession, changed_job: ChangedJob) -> None:
        """Call the hook if the submitted job is watched.

        Call this last in the transaction of the change: a hook that reads the submitted job on the session then sees
        the change, and what the hook writes commits with it.

        Args:
            session: The session of the transaction that writes the change.
            changed_job: The submitted job.

        Raises:
            Exception: What the hook raised, or an error of `guard_host_code`. The transaction has to be rolled back.
        """
        publishing_hook = self.publishing_hook
        if publishing_hook is None or not changed_job.is_watched:
            return
        try:
            async with guard_host_code(session, timeout_seconds=self.timeout_seconds):
                await publishing_hook(job_id=changed_job.job_id, tenant=changed_job.tenant, session=session)
        except Exception as error:
            self.failure = HookFailure(changed_job=changed_job, error=error)
            raise
        self.published_job = changed_job

    def record_commit_error(self, error: Exception) -> None:
        """Record an error of the commit as the hook's error, if a broken constraint caused it.

        The hook may write rows whose constraints are checked only at the commit, after the hook has returned. Nothing
        is recorded if the hook was not called.

        Args:
            error: What the write raised.
        """
        # The package has no constraint that is checked only at the commit, so the constraint was broken by what the
        # host app's code wrote.
        # PostgreSQL has then rolled the transaction back for certain.
        if self.published_job is not None and isinstance(error, IntegrityError):
            self.failure = HookFailure(changed_job=self.published_job, error=error)

    def log_failure(self) -> None:
        """Log the error of the hook, if it raised one.

        Call it after the rollback.
        """
        if self.failure is None:
            return
        logger.error(
            "The publishing hook failed for the submitted job %s of `%s` for the tenant %s",
            *self.failure.changed_job.log_arguments,
            exc_info=self.failure.error,
        )


class ChangePublisher:
    """Calls the host app's publishing hook for the changes of watched submitted jobs."""

    def __init__(self, publishing_hook: PublishingHook | None, *, timeout_seconds: float) -> None:
        """Take the host app's hook.

        Args:
            publishing_hook: The hook. None publishes nothing.
            timeout_seconds: How long one call of the hook may take.
        """
        self.publishing_hook = publishing_hook
        self.timeout_seconds = timeout_seconds

    def make_limited_publisher(self, *, max_timeout_seconds: float) -> "ChangePublisher":
        """Make a publisher for the same hook whose calls may take no longer than a given time.

        Args:
            max_timeout_seconds: The longest time of one call. A shorter time of this publisher stays.

        Returns:
            The new publisher.
        """
        return ChangePublisher(self.publishing_hook, timeout_seconds=min(self.timeout_seconds, max_timeout_seconds))

    async def publish(self, session: AsyncSession, changed_job: ChangedJob) -> None:
        """Call the hook in a transaction whose caller gets its errors as they are.

        Args:
            session: The session of the transaction that writes the change.
            changed_job: The submitted job.

        Raises:
            Exception: As from `HookAttempt.publish`.
        """
        await HookAttempt(self.publishing_hook, timeout_seconds=self.timeout_seconds).publish(session, changed_job)

    async def write_or_give_up(self, write: Callable[[HookAttempt], Awaitable[ResultT]]) -> ResultT:
        """Make a write that does not happen when the hook fails, and log the error of the hook.

        Args:
            write: Makes the write in a transaction of its own, and calls `HookAttempt.publish` as its last part.

        Returns:
            What `write` returned.

        Raises:
            PublishingHookError: The hook failed. The write is rolled back.
            Exception: Any other error of the write.
        """
        hook_attempt = HookAttempt(self.publishing_hook, timeout_seconds=self.timeout_seconds)
        try:
            return await write(hook_attempt)
        except Exception as error:
            if hook_attempt.hook_error is None:
                raise
            hook_attempt.log_failure()
            raise PublishingHookError(hook_error=hook_attempt.hook_error) from error

    async def write_in_any_case(self, write: Callable[[HookAttempt], Awaitable[ResultT]]) -> ResultT:
        """Make a write that has to happen: after an error of the hook, log that and write again without the hook.

        A constraint that fails at the commit counts as an error of the hook. When a commit step broke it, the second
        attempt fails in the same way, and its error is raised.

        Args:
            write: As for `write_or_give_up`. It may run twice.

        Returns:
            What `write` returned.

        Raises:
            Exception: An error of the write that is none of the hook.
        """
        hook_attempt = HookAttempt(self.publishing_hook, timeout_seconds=self.timeout_seconds)
        try:
            return await write(hook_attempt)
        except Exception as error:
            hook_attempt.record_commit_error(error)
            if hook_attempt.hook_error is None:
                raise
            hook_attempt.log_failure()
        return await write(HookAttempt(None, timeout_seconds=self.timeout_seconds))
