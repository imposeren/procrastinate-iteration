"""The publishing hook, by which a host app hears of the progress of its watched submitted jobs.

A host app is the app that uses this package, not a server.

Docs: architecture/jobs/observability.md#progress
"""

from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


class PublishingHook(Protocol):
    """The host app's code that hears of each change of a watched submitted job.

    Any async function with these three keyword parameters fits.
    """

    async def __call__(self, *, job_id: UUID, tenant: str, session: AsyncSession) -> None:
        """Tell the host app of the change, inside the transaction that writes it.

        The package calls it for every write of a watched submitted job's status, progress summary or ending, in a
        worker and in a process that submits. The change is already written on the session, so the hook can read it
        there. What the hook writes or sends on the session commits with the change.

        An error of the hook never keeps a submitted job from ending. In a submit, it reaches the caller. When a
        Procrastinate job begins and at a checkpoint, it is logged, the change is undone, and it is an unexpected
        error of the submitted job. In a yield or an ending, it is logged, and the change is written without the hook.

        These count as an error of the hook too:

        - It runs for longer than `JobSchedulerSettings.job_iteration_timeout_seconds`, or in a change by the
          recovery task for longer than `JobSchedulerSettings.recovery_publishing_hook_timeout_seconds`. It then gets
          an asyncio cancellation.
        - It ignores an error of the database outside a savepoint of its own, since that has undone the transaction.
        - What it added to the session cannot be written.
        - It waits for something that was cancelled, such as a task of its own.

        Args:
            job_id: The submitted job's ID.
            tenant: Its tenant.
            session: The session of the transaction. The hook never commits it, rolls it back or closes it.
        """
        ...
