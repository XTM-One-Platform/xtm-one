# SPDX-License-Identifier: Apache-2.0

"""The age of a device and the end of its life."""

from __future__ import annotations

import time
from typing import Any

from app.services.inventory import lifecycle


def lifecycle_ended(record: Any) -> bool:
    """Whether *record* carries a lifecycle tag (#4186): such a record never raises ``stale_asset``."""
    fields = getattr(record, "fields", None)
    return bool(lifecycle.marks(fields.get("tags"))) if isinstance(fields, dict) else False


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
