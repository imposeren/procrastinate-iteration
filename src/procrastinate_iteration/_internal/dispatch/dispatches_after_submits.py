"""The runs of the dispatcher after accepted submits, at once or after the commit of a caller's session.

Docs: architecture/setup.md#the-dispatch-after-a-callers-commit
Docs: architecture/setup.md#the-start-and-the-end-of-a-process
"""

import asyncio
from collections.abc import Sequence
from typing import ClassVar
from weakref import WeakKeyDictionary

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from procrastinate_iteration._internal.host_app_calls.cancellations import count_cancellations, raise_if_cancelled_since

from .dispatcher import Dispatcher


class DispatchesAfterSubmits:
    """Runs the dispatcher for the tenants of accepted submits, and keeps the tasks of the runs."""

    CANCELLATION_TIMEOUT_S: ClassVar[float] = 1
    """How long leaving waits for cancelled dispatches, which give their connections back meanwhile."""

    LEAVING_TIMEOUT_S: ClassVar[float] = 5
    """How long leaving waits for the dispatches that still run, all together."""

    def __init__(self, dispatcher: Dispatcher) -> None:
        """Keep no task yet.

        Args:
            dispatcher: The dispatcher.
        """
        self.dispatcher = dispatcher
        self.is_closed = False
        self.tasks: set[asyncio.Task[None]] = set()
        # The tenants of the submits in each session's open transaction. A session that is in here has the listeners.
        self.tenants_by_session: WeakKeyDictionary[Session, set[str]] = WeakKeyDictionary()

    async def dispatch_now(self, tenant: str) -> None:
        """Run the dispatcher after the commit of a submit's own transaction, and wait for the run.

        The run begins no further entry after a few seconds, so the submit answers soon. An error is logged, not
        raised, since the submit is committed. For the same reason, a run that leaving cancels
        ends the wait without an error, and a caller that is cancelled leaves the run going. After leaving, nothing
        runs.

        Args:
            tenant: The tenant of the submit.
        """
        if self.is_closed:
            return
        # `asyncio.wait` neither raises what the task raised nor cancels the task.
        await asyncio.wait([self.start_dispatch([tenant])])

    def dispatch_after_commit(self, session: AsyncSession, tenant: str) -> None:
        """Run the dispatcher in a task once the caller has committed, unless the transaction is rolled back.

        One task runs it for the tenants of the transaction in turn, so a commit takes one connection of the pool at a
        time.

        Args:
            session: The caller's session, in whose transaction the submit was accepted.
            tenant: The tenant of the submit.
        """
        sync_session = session.sync_session
        if sync_session not in self.tenants_by_session:
            self.tenants_by_session[sync_session] = set()
            event.listen(sync_session, "after_commit", self.start_dispatches)
            event.listen(sync_session, "after_transaction_end", self.forget_tenants)
        self.tenants_by_session[sync_session].add(tenant)

    async def close(self) -> None:
        """Wait a fixed time for the tasks, then cancel what is left.

        A later commit starts none.

        When leaving is itself cancelled, it cancels the tasks at once, and still waits for these to end.
        """
        self.is_closed = True
        if not self.tasks:
            return
        try:
            await asyncio.wait(self.tasks, timeout=self.LEAVING_TIMEOUT_S)
        finally:
            # Also when leaving is itself cancelled
            unfinished_tasks = [task for task in self.tasks if not task.done()]
            for task in unfinished_tasks:
                task.cancel()
            if unfinished_tasks:
                await asyncio.wait(unfinished_tasks, timeout=self.CANCELLATION_TIMEOUT_S)

    def start_dispatches(self, session: Session) -> None:
        """Start the runs for the tenants of a commit.

        SQLAlchemy also calls it at the end of a savepoint.
        """
        if self.is_closed or session.in_nested_transaction():
            return
        # A copy, since the set is emptied at the end of the transaction, before the task begins
        tenants = sorted(self.tenants_by_session[session])
        if tenants:
            self.start_dispatch(tenants)

    def start_dispatch(self, tenants: Sequence[str]) -> asyncio.Task[None]:
        """Start the runs for some tenants in one task that leaving waits for."""
        task = asyncio.create_task(self.run_dispatcher(tenants))
        # The event loop itself keeps only a weak reference to a task.
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def run_dispatcher(self, tenants: Sequence[str]) -> None:
        """Run the dispatcher for each tenant, until leaving cancels the task."""
        earlier_cancellations_count = count_cancellations()
        for tenant in tenants:
            # Asked for itself, since the host app's code in a run may have swallowed the cancellation
            raise_if_cancelled_since(earlier_cancellations_count)
            await self.dispatcher.run_and_log_error(tenant, occasion="submit")

    def forget_tenants(self, session: Session, transaction: SessionTransaction) -> None:
        """Forget the submits of a transaction that has ended, by a commit, a rollback or the session's close."""
        # Only the outermost transaction: SQLAlchemy also calls this at the end of a savepoint, whose submits still wait
        # for the commit.
        if transaction.parent is None:
            self.tenants_by_session[session].clear()
