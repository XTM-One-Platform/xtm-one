# SPDX-License-Identifier: Apache-2.0

"""Cancelling the decision rows of a case."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import update

logger = logging.getLogger(__name__)


async def cancel_decision_rows(db: Any, item_id: Any, reason: str) -> None:
    """Cancel the open decision rows of the item (its card), best effort."""
    from app.models.decision import Decision, DecisionEvent

    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    update(Decision)
                    .where(
                        Decision.source_type == "work_item",
                        Decision.source_id == item_id,
                        Decision.status == "open",
                    )
                    .values(status="cancelled", updated_at=datetime.now(UTC))
                    .returning(Decision.id)
                )
            ).all()
            for (decision_id,) in rows:
                db.add(DecisionEvent(decision_id=decision_id, event="cancelled", detail={"reason": reason}))
    except Exception:
        logger.warning("Mobilize decision %s: its card could not be cancelled", item_id, exc_info=True)
