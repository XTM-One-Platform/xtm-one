# SPDX-License-Identifier: Apache-2.0

"""Announcing a case once."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_event_rows, case_topics
from app.services.ctem.core.system_actor import SYSTEM_ACTOR

if TYPE_CHECKING:
    from app.services.ctem.scoping.pending_events import PendingEvents

#: The case event that records a case was announced to the loop (``ctem_case.opened`` raised).
ANNOUNCED = "announced"


def announce(
    db: AsyncSession, case: CtemCase, events: PendingEvents | None, at: datetime, *, reason: str | None = None
) -> None:
    """Queue ``ctem_case.opened`` for *case* and record it with an ``announced`` event, so it is raised once.

    Nothing is written without *events*: the scheduled backfill
    (``case_publish.announce_unannounced``) announces the case later.
    """
    if events is None:
        return

    db.add(
        case_event_rows.stamped_event(
            case.id, SYSTEM_ACTOR, ANNOUNCED, to_value=case_topics.CASE_OPENED, reason=reason, at=at
        )
    )
    events.verticals.add(case.vertical)
    events.frame(case, "created", at)
    # The event is dated at the case's creation, whenever it is raised (the backfill runs hourly).
    events.add(
        case_topics.CASE_OPENED,
        case_topics.opened_data(case),
        case_topics.case_event_id(case_topics.CASE_OPENED, case, "open"),
    )
