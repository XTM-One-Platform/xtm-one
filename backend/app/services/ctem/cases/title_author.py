# SPDX-License-Identifier: Apache-2.0

"""Whether a person set the title of a case."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.core.system_actor import SYSTEM_ACTOR


async def title_set_by_someone(db: AsyncSession, case: CtemCase) -> bool:
    """Whether the title *case* carries is one a person or an agent set (``update_ctem_case``), per its history.

    #6683: whatever its device count, which the platform keeps current.
    """
    from app.services.ctem.cases.case_title_count import recounted_title

    def words(title: str | None) -> str:
        return recounted_title(title or "", 10**9) or title or ""

    event = CtemCaseEvent
    query = select(event.to_value).where(event.case_id == case.id, event.kind == "title", event.actor != SYSTEM_ACTOR)
    held = words(case.title)
    return any(words(title) == held for title in (await db.execute(query)).scalars())
