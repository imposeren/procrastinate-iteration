"""The base of all errors of the package, and the base of those whose text is a message with details behind it."""

from collections.abc import Callable
from typing import Any, Self

from typing_extensions import override


class ProcrastinateIterationError(Exception):
    """The base of every error class of the package.

    `copy` and `pickle` make such an error again without a call of its constructor.

    Python makes a copied exception by calling its class with `args`, and fails when the constructor asks for keywords.
    """

    @override
    def __reduce__(self) -> tuple[Callable[..., Self], tuple[Any, ...], dict[str, Any]]:
        """Return how to make the error again: without its constructor, from `args` and the attributes."""
        return self._make_error_without_init, self.args, vars(self)

    # The underscore keeps the method out of the public error classes, which have this base.
    @classmethod
    def _make_error_without_init(cls, *args: object) -> Self:
        """Make an error that has only its `args`.

        Its attributes are set by the caller.
        """
        error = cls.__new__(cls)
        # Not through `__new__`: that of an `OSError` leaves `args` empty when the class has a constructor of its own.
        error.args = args
        return error


class DetailedError(ProcrastinateIterationError):
    """An error with a message that is the same for every such mistake, and the values of this one."""

    details: str | None
    """See `__init__`."""

    def __init__(self, message: str, *, details: str | None = None) -> None:
        """Make the error, whose text holds the message and the details.

        Args:
            message: What is wrong, in words that are the same for every such mistake, since an error tracker groups
                by them.
            details: The names and values of this mistake, without anything of the database address. None when the
                message says everything.
        """
        super().__init__(message)
        self.details = details

    @override
    def __str__(self) -> str:
        """Return the message, with the details when there are any."""
        message = super().__str__()
        return message if self.details is None else f"{message} ({self.details})"
