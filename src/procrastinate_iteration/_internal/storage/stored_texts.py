"""The stored form of a short text of the host app, such as a reason.

Docs: architecture/jobs/observability.md#the-end-cause
Docs: architecture/jobs/fairness.md#the-pending-reason
"""

import re

REPLACEMENT_CHARACTER = "\ufffd"

UNSTORABLE_CHARACTER_PATTERN = re.compile("[\x00\ud800-\udfff]")
"""What a text of PostgreSQL cannot hold: the NUL character, and one half of a surrogate pair."""


def make_storable_text(text: str | None) -> str | None:
    """Replace the characters that PostgreSQL cannot hold.

    Args:
        text: A text that the host app's code gave, or None when it gave none.

    Returns:
        The text with U+FFFD in place of each such character, or None.
    """
    return None if text is None else UNSTORABLE_CHARACTER_PATTERN.sub(REPLACEMENT_CHARACTER, text)
