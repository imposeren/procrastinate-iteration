"""The names of the queues that the package uses by default.

Docs: architecture/jobs/queues-and-priorities.md#queues-and-priority-values
"""

from collections.abc import Mapping
from types import MappingProxyType

from procrastinate_iteration.definitions import JobKind

DEFAULT_QUEUES: Mapping[JobKind, str] = MappingProxyType(
    {
        JobKind.BATCH: "procrastinate_iteration.batch",
        # Not `latency-sensitive`, which would be longer than `MAX_QUEUE_NAME_BYTES`
        JobKind.LATENCY_SENSITIVE: "procrastinate_iteration.latency",
    }
)
"""The queue of the submitted jobs of a kind whose job definition names none."""

SYSTEM_QUEUE = "procrastinate_iteration.system"
"""The queue of the package's own work."""

MAX_QUEUE_NAME_BYTES = 40
"""The longest name of a queue, in bytes of UTF-8.

Procrastinate notifies on the channel `procrastinate_queue_v1#` plus the queue's name. PostgreSQL refuses a channel name
above 63 bytes, and the prefix takes 23 of them.
"""
