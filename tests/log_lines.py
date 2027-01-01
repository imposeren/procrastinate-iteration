"""The lines that the package wrote to its log in a test."""

import pytest


def get_package_log_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    """Return the level and the text of each line of the package."""
    return [(level, line) for name, level, line in caplog.record_tuples if name == "procrastinate_iteration"]
