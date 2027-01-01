# SPDX-License-Identifier: Apache-2.0

"""The decisions that keep a signal discarded until a restore: a person's dismissal, and what the platform set aside.

One set read by every pass, sweep and repair (#7548): a signal under one of these codes is not decided again by a
sighting or a re-check, is not deleted by retention and is not merged away by a repair.
"""

from __future__ import annotations

from typing import Any

#: A signal a person dismissed (#1505).
DISMISSED_CODE = "dismissed_by_user"
#: A signal the platform set aside (#7548): its coverage case was closed by a person's decision, or its device is
#: covered now. ``reason_params``: ``why`` (:data:`WHY`) and, for a close, ``case_id``.
SET_ASIDE_CODE = "set_aside_by_platform"

#: The codes only a restore lifts.
HELD_CODES: frozenset[str] = frozenset({DISMISSED_CODE, SET_ASIDE_CODE})


def held_until_restored(decision: Any) -> bool:
    """Whether the *decision* record of a signal is one only a restore lifts (pure)."""
    return isinstance(decision, dict) and decision.get("reason_code") in HELD_CODES
