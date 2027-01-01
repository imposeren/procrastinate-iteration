"""Telling a cancellation of the current task from one of something that it waits for.

Docs: architecture/setup.md#the-usage-guards-calls
"""

import asyncio


def count_cancellations() -> int:
    """Count the cancellations of the current task that were asked for and not taken back.

    Returns:
        The count. A piece of work takes it at its start and compares with it later.
    """
    current_task = asyncio.current_task()
    return 0 if current_task is None else current_task.cancelling()


def is_cancelled_since(earlier_cancellations_count: int) -> bool:
    """Return whether something asked to cancel the current task after a count was taken.

    A cancellation of something that the task only waits for does not count, and neither does one taken back.

    Args:
        earlier_cancellations_count: What `count_cancellations` gave at the start of the work.
    """
    return count_cancellations() > earlier_cancellations_count


def raise_if_cancelled_since(earlier_cancellations_count: int) -> None:
    """Let a cancellation through if one came after a count was taken.

    An earlier one does not matter: a caller of `submit` may be cleaning up after its own cancellation.

    Args:
        earlier_cancellations_count: What `count_cancellations` gave at the start of the work.

    Raises:
        asyncio.CancelledError: The current task was cancelled since then.
    """
    if is_cancelled_since(earlier_cancellations_count):
        raise asyncio.CancelledError
