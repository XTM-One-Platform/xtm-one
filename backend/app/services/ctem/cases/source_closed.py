# SPDX-License-Identifier: Apache-2.0

"""Whether a source closed a member."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCaseIssue
from app.services.ctem.risks import close_reasons


async def closed_by_source(db: AsyncSession, member: CtemCaseIssue) -> bool:
    """Whether the newest close of *member* is a source close."""
    key = (member.case_id, f"{member.source}:{member.external_id}")
    return key in await close_reasons.source_closed(db, [key])
