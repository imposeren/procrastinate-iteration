"""Running code of the host app inside a transaction of the package: a commit step or the publishing hook.

A host app is the app that uses this package, not a server.

Docs: architecture/setup.md#sessions-and-transactions
Docs: architecture/jobs/loop.md#the-commit-step
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from psycopg.pq import TransactionStatus
from sqlalchemy.ext.asyncio import AsyncSession
from typing_extensions import override

from procrastinate_iteration._internal.base_errors import ProcrastinateIterationError
from procrastinate_iteration._internal.storage.database import get_psycopg_connection
from procrastinate_iteration.definitions import CommitStep
from procrastinate_iteration.errors import JobSchedulerError

from .cancellations import count_cancellations, raise_if_cancelled_since


class HostCodeError(ProcrastinateIterationError):
    """The base of the errors that say how code of the host app failed in a transaction of the package."""


class HostCodeOverrunError(HostCodeError, TimeoutError):
    """Code of the host app ran in a transaction for longer than it may, and was cut."""

    timeout_seconds: float
    """See `__init__`."""

    def __init__(self, *, timeout_seconds: float) -> None:
        """Make the error.

        Args:
            timeout_seconds: How long the code might take.
        """
        super().__init__("The host app's code in a transaction ran for longer than it may")
        self.timeout_seconds = timeout_seconds

    @override
    def __str__(self) -> str:
        """Return the message with the time."""
        return f"{super().__str__()} (timeout in seconds: {self.timeout_seconds})"


class CommitStepCall:
    """Runs a commit step inside a write, and keeps the error if the step raises one.

    The error that leaves the transaction does not say where it was raised, since the step's own statements raise
    database errors too.
    """

    error: Exception | None
    """What the last run of the step raised, or None when it raised nothing or has not run."""

    def __init__(self, commit_step: CommitStep, *, timeout_seconds: float) -> None:
        """Take the step of a job iteration.

        Args:
            commit_step: The step.
            timeout_seconds: How long one run of it may take.
        """
        self.commit_step = commit_step
        self.timeout_seconds = timeout_seconds
        self.error = None

    async def run(self, session: AsyncSession) -> None:
        """Run the step in a transaction, once per attempt of its write.

        Args:
            session: The session of the transaction.

        Raises:
            Exception: What the step raised, or an error of `guard_host_code`. The transaction has to be rolled back.
        """
        self.error = None
        try:
            async with guard_host_code(session, timeout_seconds=self.timeout_seconds):
                await self.commit_step(session)
        except Exception as error:
            self.error = error
            raise


@asynccontextmanager
async def guard_host_code(session: AsyncSession, *, timeout_seconds: float) -> AsyncGenerator[None]:
    """Limit and check the host app's code that the block calls in a transaction, and flush what it left on the session.

    A failure of the code thereby shows here, and not in a later statement or in the commit. Only a constraint that
    the host app's schema checks at the commit still fails there. After an error the transaction has to be rolled back.

    Args:
        session: The session that the code gets. A session with `autoflush=False` is not flushed.
        timeout_seconds: How long the code may take.

    Raises:
        HostCodeOverrunError: The code ran over its time, whatever it made of the cut.
        JobSchedulerError: The code waited for something that was cancelled, it ignored an error of the database, or it
            ended the transaction with a commit, a rollback or a close.
        asyncio.CancelledError: The current task was cancelled from outside meanwhile, whatever the code made of it.
        Exception: What the code raised.
    """
    earlier_cancellations_count = count_cancellations()
    transaction = session.sync_session.get_transaction()
    timeout = asyncio.timeout(timeout_seconds)
    try:
        async with timeout:
            yield
            # Before the flush, which would begin another transaction on a caller's session.
            if session.sync_session.get_transaction() is not transaction:
                raise make_ended_transaction_error()
            if session.autoflush:
                await session.flush()
    except (Exception, asyncio.CancelledError) as error:
        raise_if_cancelled_since(earlier_cancellations_count)
        if timeout.expired():
            raise HostCodeOverrunError(timeout_seconds=timeout_seconds) from error
        if isinstance(error, asyncio.CancelledError):
            raise JobSchedulerError("The host app's code waited for something that was cancelled") from error
        raise
    raise_if_cancelled_since(earlier_cancellations_count)
    if timeout.expired():
        raise HostCodeOverrunError(timeout_seconds=timeout_seconds)
    transaction_status = (await get_psycopg_connection(session)).info.transaction_status
    # PostgreSQL answers the commit of a failed transaction with a rollback and without an error.
    if transaction_status == TransactionStatus.INERROR:
        raise JobSchedulerError("The host app's code ignored an error of the database, so its transaction is lost")
    # The session does not notice when a statement or its connection ends the transaction.
    if transaction_status == TransactionStatus.IDLE:
        raise make_ended_transaction_error()


def make_ended_transaction_error() -> JobSchedulerError:
    """Make the error for code that ended the transaction, whose later writes would not commit with its own."""
    return JobSchedulerError("The host app's code ended the transaction of the session that it got")
