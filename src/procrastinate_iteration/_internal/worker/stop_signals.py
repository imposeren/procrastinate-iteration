"""The signals that tell a worker to stop, and the handlers that the host app had for them.

Docs: architecture/jobs/stopping-and-cancellation.md#a-worker-that-is-told-to-stop
"""

import asyncio
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import ClassVar


class StopSignalHandlers:
    """The handlers of the stop signals on one event loop."""

    STOP_SIGNALS: ClassVar[tuple[signal.Signals, ...]] = (signal.SIGINT, signal.SIGTERM)

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        """Take the event loop.

        Args:
            loop: The running event loop.
        """
        self.loop = loop

    @contextmanager
    def handle(self, request_stop: Callable[[], None]) -> Iterator[None]:
        """Handle SIGTERM and SIGINT inside the block, and put the handlers from before back at its end.

        Where the event loop takes no handlers, such as outside the main thread, the signals stay with the host app.

        Args:
            request_stop: Called on the event loop for each signal.

        Yields:
            Nothing.
        """
        restore_handler_functions: list[Callable[[], None]] = []
        try:
            for stop_signal in self.STOP_SIGNALS:
                restore_handler = self.make_restore_handler(stop_signal)
                try:
                    self.loop.add_signal_handler(stop_signal, request_stop)
                except (NotImplementedError, RuntimeError, ValueError):
                    break
                restore_handler_functions.append(restore_handler)
            yield
        finally:
            for restore_handler in restore_handler_functions:
                restore_handler()

    def make_restore_handler(self, stop_signal: signal.Signals) -> Callable[[], None]:
        """Return a function that puts back the handler that a signal has now."""
        process_handler = signal.getsignal(stop_signal)
        # A handler that the host app gave to the event loop. For such a signal, `getsignal` knows only a function of
        # asyncio's that does nothing, and asyncio has no public way to ask for the real one. Without it, the process
        # would ignore the signal after the worker run.
        loop_handle = getattr(self.loop, "_signal_handlers", {}).get(stop_signal)

        def restore_handler() -> None:
            if loop_handle is not None:
                self.loop.add_signal_handler(stop_signal, loop_handle._callback, *loop_handle._args)
                return
            self.loop.remove_signal_handler(stop_signal)
            # None stands for a handler that was not set from Python, which cannot be set again.
            if process_handler is not None:
                signal.signal(stop_signal, process_handler)

        return restore_handler
