# SPDX-License-Identifier: Apache-2.0

"""The age of a device and the end of its life."""

from __future__ import annotations

import time
from typing import Any

#: The inventory tags that state a lifecycle end (``ctem_case_asset_retire.LIFECYCLE_TAGS``).
LIFECYCLE_TAGS: frozenset[str] = frozenset({"archived", "decommissioned", "retired"})


def lifecycle_ended(record: Any) -> bool:
    """Whether *record* carries a lifecycle tag (#4186): such a record never raises ``stale_asset``."""
    fields = getattr(record, "fields", None)
    tags = fields.get("tags") if isinstance(fields, dict) else None
    if not isinstance(tags, list):
        return False
    return any(str(t).strip().lower() in LIFECYCLE_TAGS for t in tags)


def reason(detail: str, evidence: dict[str, Any], stale_days: int) -> str:
    if detail == "orphaned":
        return "no sync owns this asset any more: the sync that wrote it was deleted"
    # #4210: the day count and the threshold live in the evidence, never in the label the case
    # title is built from, so a case keeps a true title when the threshold moves.
    return "not seen by its source"


def clock() -> float:
    return time.monotonic()


def past(deadline: float | None) -> bool:
    return deadline is not None and clock() >= deadline
