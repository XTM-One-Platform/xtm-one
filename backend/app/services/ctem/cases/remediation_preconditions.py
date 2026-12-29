# SPDX-License-Identifier: Apache-2.0

"""What must be decided before a remediation starts."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCaseEvent


async def remediation_preconditions(db: AsyncSession, case_id: Any) -> list[str]:
    """The preconditions of the remediation option last chosen on *case_id* (#2947), read from its outcome note.

    ``decide_ctem_case_remediation`` writes them on the case whoever decided; the
    ticket the Mobilize step opens carries them. Empty when none was chosen or none given.
    """
    from sqlalchemy import or_, select

    from app.services.ctem.cases import decision_notes

    notes = (
        await db.execute(
            select(CtemCaseEvent.reason)
            .where(
                CtemCaseEvent.case_id == case_id,
                CtemCaseEvent.kind == "note",
                # The markdown note (#4361) and the older plain one read the same.
                or_(*(CtemCaseEvent.reason.like(p) for p in decision_notes.DECIDED_NOTE_LIKE)),
            )
            .order_by(CtemCaseEvent.at.desc())
            .limit(1)
        )
    ).scalar()
    return decision_notes.preconditions_of_note(notes)
