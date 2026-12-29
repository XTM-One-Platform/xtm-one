# SPDX-License-Identifier: Apache-2.0

"""The titles of the cases on a family of findings."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.scoping import finding_families

#: #4557: the axis of the family key (``<kind>:finding/<family>``, ``migrate_cryptography:tls/<id>``).
FINDING_FAMILY_AXES: tuple[str, ...] = (":finding/", f"{finding_families.MIGRATE_CRYPTOGRAPHY}:tls/")


def is_finding_family_key(key: str) -> bool:
    """#4557: whether a case key is the key of an OpenAEV weakness family (pure)."""
    return any(axis in key for axis in FINDING_FAMILY_AXES) and not key.startswith(
        "migrate_cryptography:pqc_readiness/"
    )


async def retitle_finding_family(db: AsyncSession, case: CtemCase) -> None:
    """#4557: count the hosts a weakness family case holds in its title (``<weakness> on <N> hosts``).

    The weakness words are the title's own (the part before its last `` on ``); the count is the
    case's open members. A changed title is carried onto the case's open decisions (#4227).
    """
    title = case.title or ""
    if " on " not in title:
        return

    await db.flush()
    count = (
        await db.execute(
            select(func.count())
            .select_from(CtemCaseIssue)
            .where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))
        )
    ).scalar_one()
    count = int(count or 0)
    if count <= 1:
        return
    new = finding_families.finding_family_title(title.rsplit(" on ", 1)[0], count)
    if new != title:
        case.title = new
        from app.services.ctem.cases.decision_titles import refresh_open_decisions

        await refresh_open_decisions(db, case.id, title, new)
