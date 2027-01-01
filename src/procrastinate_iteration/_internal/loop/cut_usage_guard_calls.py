"""The calls of the usage guard that a run has cut and does not wait for.

Docs: architecture/jobs/observability.md#logs
"""

import asyncio
from collections.abc import Callable
from typing import Any


class CutUsageGuardCalls:
    """The cancelled tasks of cut calls, held until each of them ends."""

    def __init__(self) -> None:
        self.tasks: set[asyncio.Task[Any]] = set()

    def keep(self, task: asyncio.Task[Any], *, log_error: Callable[[BaseException], None]) -> None:
        """Hold a task until it ends, and log its error if it ends with one.

        Args:
            task: The task, which the caller has cancelled.
            log_error: Logs the error.
        """

        def forget_and_log_error(ended_task: asyncio.Task[Any]) -> None:
            self.tasks.discard(ended_task)
            error = None if ended_task.cancelled() else ended_task.exception()
            if error is not None:
                log_error(error)

        # The event loop itself keeps only a weak reference to a task.
        self.tasks.add(task)
        task.add_done_callback(forget_and_log_error)
