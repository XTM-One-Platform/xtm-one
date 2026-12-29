# SPDX-License-Identifier: Apache-2.0

"""The time a pass or a step may still spend."""

from __future__ import annotations

import time


def past_deadline(deadline: float | None) -> bool:
    """#4094: whether a step's ``time.monotonic()`` deadline has passed (``None``: never)."""
    return deadline is not None and time.monotonic() >= deadline
