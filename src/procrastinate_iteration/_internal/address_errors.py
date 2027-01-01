"""Errors whose text could show the database address, which no message or log line of the package may hold.

Docs: architecture/setup.md#what-a-host-app-passes-in
"""

from collections.abc import Sequence

import psycopg


def describe_address_error(error: BaseException) -> str | None:
    """Name the classes of an error of Procrastinate's own connections, when its text could show their address.

    Args:
        error: What a call on Procrastinate's pool raised.

    Returns:
        The names of the classes of the error and of everything chained to it. The caller shows them in place of the
        error. None when the error came from no connection, so it can be shown as it is.
    """
    chained_errors = get_chained_errors(error)
    if not any(isinstance(chained_error, (psycopg.Error, OSError)) for chained_error in chained_errors):
        return None
    return ", ".join(type(chained_error).__name__ for chained_error in chained_errors)


def get_chained_errors(error: BaseException) -> Sequence[BaseException]:
    """Return an error with its causes and contexts, each once."""
    chained_errors: list[BaseException] = []
    remaining_errors: list[BaseException | None] = [error]
    while remaining_errors:
        chained_error = remaining_errors.pop()
        if chained_error is not None and chained_error not in chained_errors:
            chained_errors.append(chained_error)
            remaining_errors += [chained_error.__context__, chained_error.__cause__]
    return chained_errors
