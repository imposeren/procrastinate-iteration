"""The call recorder of a job iteration, which tells a call that the loop cut from one that was cancelled otherwise.

Docs: architecture/jobs/loop.md#the-call-recorder
"""

import asyncio

from typing_extensions import override

from procrastinate_iteration.usage_guard import CallRecorder


class JobIterationCallRecorder(CallRecorder):
    """The call recorder that the loop hands a job iteration.

    The loop runs the job iteration inside `timeout`. A call that this timeout cancels, or that is still open after it,
    is noted with a `TemporaryError` whose outcome is "unknown". A cancellation that comes while the timeout has not
    expired, such as one at a worker's stop or of a shorter timeout inside the job iteration, is an unknown result.
    """

    def __init__(self, timeout: asyncio.Timeout) -> None:
        """Make a recorder that holds no call yet.

        Args:
            timeout: The timeout at the longest job iteration time. It need not be entered yet.
        """
        super().__init__()
        self.timeout = timeout

    @override
    def _is_job_iteration_cut(self) -> bool:
        """Return whether the timeout has expired.

        The timeout says so before its cancellation reaches the call.
        """
        return self.timeout.expired()
