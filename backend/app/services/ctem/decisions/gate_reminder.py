# SPDX-License-Identifier: Apache-2.0

"""The CTEM loop's reminder on a decision whose owner has no inbox for it (#6475).

The loop files a reminder for the owner of a waiting decision, keyed
``gate_answered.GATE_REMINDER_PREFIX`` + ``CASE_ID:DECISION_ITEM_ID`` (#5605). A
desk's "Gate reminder" inbox writes it on the decision (#5969). Any agent
holding the CTEM tools owns the decisions it files, and most have neither that
inbox nor the tools to work it: the reminder reached nobody. The platform then
writes the note itself. The text is fixed: the filing agent, which may only
read the decision, puts no words on it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.core.utils import format_exception_message, safe_uuid

logger = logging.getLogger(__name__)


def reminded_decision(correlation_key: str | None) -> str | None:
    """The decision item a reminder key names, else ``None``."""
    from app.agents.gate_answered import GATE_REMINDER_PREFIX

    key = str(correlation_key or "")
    if not key.startswith(GATE_REMINDER_PREFIX):
        return None
    wid = safe_uuid(key.rpartition(":")[2])
    return str(wid) if wid is not None else None


async def relay_reminder(reminder: Mapping[str, Any], *, user_id: str | None, reader: Any) -> str | None:
    """Write *reminder* on the decision it names; the decision's id, or ``None`` when nothing was written.

    Only a decision the filing agent reads, owned by the agent the reminder is
    for, that still waits on a person. Never raises.
    """
    wid = reminded_decision(reminder.get("correlation_key"))
    if wid is None or not reminder.get("owner_agent_id"):
        return None
    from app.core.database import async_session
    from app.models.work_item import WorkItem
    from app.services.work_item import get_work_item, stamped_note

    try:
        if await get_work_item(wid, user_id=user_id, reader=reader) is None:
            return None
        now = datetime.now(UTC)
        async with async_session() as db:
            item = (
                await db.execute(select(WorkItem).where(WorkItem.id == safe_uuid(wid)).with_for_update())
            ).scalar_one_or_none()
            if (
                item is None
                or not item.needs_human
                or item.status not in ("open", "blocked")
                or str(item.owner_agent_id) != str(reminder["owner_agent_id"])
            ):
                return None
            due = f" It is due {item.due_at:%d %B %Y at %H:%M} UTC." if item.due_at else ""
            note = stamped_note(f"REMINDER from the CTEM loop: this decision still waits for your answer.{due}", now)
            item.description = f"{note}\n\n{item.description}" if item.description else note
            item.last_activity_at = now
            await db.commit()
    except Exception as exc:
        logger.warning("Reminder on decision %s not written: %s", wid, format_exception_message(exc))
        return None
    return wid
