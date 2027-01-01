"""Tests of the values of a submitted job that is read, where making them can fail.

Docs: architecture/jobs/observability.md#progress
"""

from typing import Any

import pytest

from procrastinate_iteration.submitted_jobs import DoneWork

# ---- Side cases ----


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("counts", "error_text"),
    [
        pytest.param({"done_count": True}, "`done_count` has to be of the type `int`, not `bool`", id="bool"),
        pytest.param(
            {"done_count": None}, "`done_count` has to be of the type `int`, not `NoneType`", id="no-done-count"
        ),
        pytest.param(
            {"done_count": 0, "total_count": 1.5},
            "`total_count` has to be of the type `int` or None, not `float`",
            id="total",
        ),
    ],
)
def test_count_of_wrong_type_is_refused(counts: dict[str, Any], error_text: str):
    with pytest.raises(TypeError) as error_info:
        DoneWork(**counts)

    assert str(error_info.value) == error_text


@pytest.mark.side_case
@pytest.mark.parametrize(
    ("counts", "error_text"),
    [
        pytest.param(
            {"done_count": -1}, "`done_count` has to be a number from 0 to 9223372036854775807", id="below-zero"
        ),
        pytest.param(
            {"done_count": 0, "total_count": 2**63},
            "`total_count` has to be a number from 0 to 9223372036854775807",
            id="above-largest-bigint",
        ),
    ],
)
def test_count_that_job_record_cannot_hold_is_refused(counts: dict[str, int], error_text: str):
    with pytest.raises(ValueError, match="has to be a number") as error_info:
        DoneWork(**counts)

    assert str(error_info.value) == error_text
