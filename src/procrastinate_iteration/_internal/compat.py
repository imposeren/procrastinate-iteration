"""The features of newer Python versions that the package uses, with a form of its own for the older ones.

Docs: architecture/migrations.md#the-tables
"""

import secrets
import sys
import time
from uuid import UUID

if sys.version_info >= (3, 14):
    from uuid import uuid7
else:
    NANOSECONDS_PER_MILLISECOND = 1_000_000

    # The layout of the UUID, from the highest bit down
    VERSION = 7
    """The version of every UUID that `uuid7` makes."""

    RANDOM_A_BITS = 12
    """The size of the random part between the version and the variant."""

    VARIANT = 0b10
    """The variant of every UUID that RFC 9562 defines."""

    RANDOM_B_BITS = 62
    """The size of the random part after the variant."""

    def uuid7() -> UUID:
        """Make a new UUID of version 7, as RFC 9562 lays it out: the time in milliseconds, then random bits.

        Returns:
            The UUID. Two of the same millisecond have no order between them.
        """
        # From the highest bit down: 48 bits of time, 4 of version, 12 random, 2 of variant, 62 random.
        value = time.time_ns() // NANOSECONDS_PER_MILLISECOND
        value = value << 4 | VERSION
        value = value << RANDOM_A_BITS | secrets.randbits(RANDOM_A_BITS)
        value = value << 2 | VARIANT
        value = value << RANDOM_B_BITS | secrets.randbits(RANDOM_B_BITS)
        return UUID(int=value)
