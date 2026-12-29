# SPDX-License-Identifier: Apache-2.0

"""The note that corrects a reason."""

from __future__ import annotations


def corrected_reason(note: object) -> str:
    """The reason :data:`REASON_CORRECTED_NOTE` gave back, ``""`` when *note* is another one (pure)."""
    text = str(note or "")
    return text.removeprefix(CORRECTED_HEAD) if text.startswith(CORRECTED_HEAD) else ""


#: The note the boot repair writes when it gives an accepted case back the reason its card proposed (#5939).
REASON_CORRECTED_NOTE = (
    "Accepted reason corrected: the card's proposed reason replaces the option text recorded at the accept. {reason}"
)


#: How that note starts, before the reason itself.
CORRECTED_HEAD = REASON_CORRECTED_NOTE.partition("{reason}")[0]
