# SPDX-License-Identifier: Apache-2.0

"""Flagging the open decisions a new fact makes stale."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.services.ctem.cases import decision_group_cards, decision_notes
from app.services.ctem.scoping import stale_decisions

logger = logging.getLogger(__name__)


#: The payload key set when the case moved to another fixed version after the filing.
STALE_KEY = "stale_target"


NOTE = (
    "Case retargeted from {old} to {new}: this decision was filed for {old}, which no longer closes the case. "
    "Its options may name {old}: cancel it with a note naming its replacement and file it again for {new}."
)


#: The ``payload.answer`` key set on an answer recorded but not applied for that reason.
NOT_APPLIED_KEY = "not_applied"


def version_text(value: object) -> str | None:
    text = value.strip() if isinstance(value, str) else ""
    return text or None


async def flag_open_decisions(db: Any, case: Any, *, old: str | None, new: str | None, now: datetime) -> list[Any]:
    """Note and mark stale every open decision of *case* filed for a version other than *new*; answers them.

    A decision records the version it was filed for (``filed_for_version``);
    one filed before #3484 counts as filed for *old*. Nothing is written when
    *new* is empty or a decision was filed for *new* or for no version.
    """
    target = version_text(new)
    if target is None:
        return []
    from app.services.work_item import stamped_note

    case_id = str(case.id)
    try:
        found = await stale_decisions.open_decisions(db, case_id)
    except SQLAlchemyError:
        # The retarget commits whatever the work-item read answers; a decision left unflagged
        # still reads stale on the case (decision_version: filed for a version the case no longer holds).
        logger.warning("CTEM case %s: open decisions unreadable at retarget; none flagged", case_id, exc_info=True)
        return []
    flagged: list[Any] = []
    for item in found:
        key = getattr(item, "correlation_key", None)
        payload = dict(getattr(item, "payload", None) or {})
        if str(stale_decisions.case_id_of_key(key) or "") != case_id:
            continue
        filed = version_text(payload.get(decision_notes.FILED_FOR_KEY)) or version_text(old)
        if filed is None or filed == target or payload.get(decision_notes.RETARGETED_TO_KEY) == target:
            continue
        item.payload = {
            **payload,
            decision_notes.FILED_FOR_KEY: filed,
            STALE_KEY: True,
            decision_notes.RETARGETED_TO_KEY: target,
        }
        note = stamped_note(NOTE.format(old=filed, new=target), now)
        item.description = f"{note}\n\n{item.description}" if item.description else note
        item.last_activity_at = now
        flagged.append(item)
    if flagged:
        try:
            # A flagged decision waiting on a group card leaves it (#3496): the group's answer never reaches it.
            # It runs under its own savepoint: a database error there never poisons the retarget's transaction.
            await decision_group_cards.release_stale_members(db, flagged, now=now)
        except SQLAlchemyError:
            # The answer paths still refuse it (stale_retarget); the next retarget or prune retries nothing.
            logger.warning("CTEM case %s: stale grouped decisions not released", case_id, exc_info=True)
    return flagged
