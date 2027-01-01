"""The mark that `job_iteration` leaves on a method, and finding the marked methods of a job definition.

Docs: architecture/jobs/loop.md#idempotent-job-iterations
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

IDEMPOTENT_ATTRIBUTE_NAME = "_procrastinate_iteration_idempotent"


@dataclass(frozen=True, slots=True, kw_only=True)
class JobIterationMethod:
    """A method of a job definition that is marked, or that overrides a marked one."""

    name: str
    """The method's name."""

    idempotent: bool | None
    """What the mark declares, or None for a method without a mark that overrides a marked one."""


def mark_job_iteration(method: Callable[..., Any], *, idempotent: bool) -> None:
    """Mark a function as a job iteration, with its author's declaration.

    Args:
        method: The function that becomes a method of a job definition.
        idempotent: Whether running it twice leaves the same result as running it once.
    """
    setattr(method, IDEMPOTENT_ATTRIBUTE_NAME, idempotent)


def find_job_iterations(definition_class: type) -> list[JobIterationMethod]:
    """Return the job iterations of a class, the inherited ones included.

    A method that overrides a marked one without a mark of its own is in the list too, since its new body may not
    be idempotent and nobody declared whether it is.

    Args:
        definition_class: The class of a job definition.

    Returns:
        The job iterations in the order of their definition, those of the base classes first.
    """
    declarations: dict[str, bool | None] = {}
    for owner in reversed(definition_class.__mro__):
        for name, member in vars(owner).items():
            mark = getattr(member, IDEMPOTENT_ATTRIBUTE_NAME, None)
            # An object that answers every name, such as a `Mock`, gives something else than a `bool`.
            idempotent = mark if isinstance(mark, bool) else None
            if idempotent is not None or name in declarations:
                declarations[name] = idempotent
    return [JobIterationMethod(name=name, idempotent=idempotent) for name, idempotent in declarations.items()]
