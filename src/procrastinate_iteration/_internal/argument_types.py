"""The check of the types that the host app's code passes to the package's errors and answers.

Docs: architecture/jobs/retries-and-limits.md#typed-errors
Docs: architecture/usage-guard.md#errors-of-a-usage-guard
"""


def check_argument_type(name: str, value: object, expected_type: type, *, allow_none: bool = False) -> None:
    """Raise when an argument has another type than its annotation says.

    The error leaves the value out.

    Args:
        name: The argument's name.
        value: The argument.
        expected_type: The class of which the value is an instance. A `bool` is no `int` here.
        allow_none: Whether None is a value of the argument too.

    Raises:
        TypeError: The value has another type.
    """
    if value is None and allow_none:
        return
    if not isinstance(value, expected_type) or (isinstance(value, bool) and expected_type is not bool):
        type_text = f"`{expected_type.__name__}`{' or None' if allow_none else ''}"
        raise TypeError(f"`{name}` has to be of the type {type_text}, not `{type(value).__name__}`")
