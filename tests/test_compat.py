"""Tests of the ID of a job record.

Docs: architecture/migrations.md#the-tables
"""

import time
import uuid

import pytest

from procrastinate_iteration._internal.compat import uuid7

# ---- Main cases ----


@pytest.mark.main_case
def test_uuids_made_at_same_time_differ():
    job_ids = {uuid7() for _ in range(1000)}

    assert len(job_ids) == 1000


# ---- Side cases ----


# Other tools would read the ID as one of another kind.
@pytest.mark.side_case
def test_uuid_has_version_and_variant_of_rfc_9562():
    job_id = uuid7()

    assert job_id.version == 7
    assert job_id.variant == uuid.RFC_4122


# With another beginning, new rows would land all over the index of the IDs instead of at its end.
@pytest.mark.side_case
def test_uuid_starts_with_time_in_milliseconds():
    milliseconds_before = time.time_ns() // 1_000_000
    job_id = uuid7()
    milliseconds_after = time.time_ns() // 1_000_000

    assert milliseconds_before <= int.from_bytes(job_id.bytes[:6]) <= milliseconds_after
