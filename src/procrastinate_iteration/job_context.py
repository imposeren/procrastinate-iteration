"""The context of the running job, which a host app's logging adds to its lines.

A host app is the app that uses this package, not a server.

Docs: architecture/jobs/observability.md#logs
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

# What a host app uses. The package itself also imports `open_running_job_context`.
__all__ = ["RunningJobContext", "get_running_job_context"]


@dataclass(frozen=True, slots=True, kw_only=True)
class RunningJobContext:
    """The submitted job whose Procrastinate job runs in the current asyncio task."""

    tenant: str
    """The tenant that the submit named."""

    job_id: UUID
    """The submitted job's ID, as `SubmitAccepted.job_id` gave it."""

    job_definition_name: str
    """The registered name of its job definition."""

    request_id: str | None
    """The request ID that the submit kept, or None when it had none."""


_current_context: ContextVar[RunningJobContext | None] = ContextVar("procrastinate_iteration_running_job", default=None)


def get_running_job_context() -> RunningJobContext | None:
    """Return the context of the running job, for the host app's logging.

    A logging filter or formatter of the host app calls it for each line, so the lines of the host app's own code
    and of the libraries that it calls carry the submitted job too.

    Returns:
        The context, or None while no submitted job runs here.
    """
    return _current_context.get()


@contextmanager
def open_running_job_context() -> Iterator[Callable[[RunningJobContext], None]]:
    """Open a block for one Procrastinate job, whose submitted job is known only later.

    Only the package calls it.

    Yields:
        A function that makes a context the one of the running job, until the end of the block. Before its call, the
        block has no context.
    """

    def set_context(context: RunningJobContext) -> None:
        _current_context.set(context)

    token = _current_context.set(None)
    try:
        yield set_context
    finally:
        _current_context.reset(token)
