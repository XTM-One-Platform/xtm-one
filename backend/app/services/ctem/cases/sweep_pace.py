# SPDX-License-Identifier: Apache-2.0

"""How often the case sweep runs and what it takes at once."""

from __future__ import annotations

#: Most signals the sweep opens cases for in one pass.
SWEEP_BATCH = 500


#: How long a cursor is kept: past it the next sweep starts from the first step.
SWEEP_STEP_SECONDS = 6 * 3600


#: The cadence of the scheduled sweep when ``CTEM_CASE_SWEEP_SECONDS`` is not set.
DEFAULT_SWEEP_SECONDS = 3600


def sweep_seconds() -> int:
    """``CTEM_CASE_SWEEP_SECONDS`` (at least 60), else hourly."""
    import os

    try:
        value = int(os.environ.get("CTEM_CASE_SWEEP_SECONDS") or DEFAULT_SWEEP_SECONDS)
    except ValueError:
        value = DEFAULT_SWEEP_SECONDS
    return max(60, value)
