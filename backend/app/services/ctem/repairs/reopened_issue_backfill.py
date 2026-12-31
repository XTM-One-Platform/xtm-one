# SPDX-License-Identifier: Apache-2.0

"""Reopen the issues of the cases a build before #7484 reopened without them.

An open case no version closes, whose every issue was closed by "host declared since" while a check still proves the
exposure: the reopening moved the case and left its issues closed. They open again, with their event. Nothing else is
written: no state, no card, no notification, no run. A case with an open issue is left as it is, so a second run writes
nothing. ``recounted`` is how many of the open cases count more devices since #7484, for the log.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.services.ctem.assets import case_check_evidence, case_devices
from app.services.ctem.cases import undone_close
from app.services.ctem.cases.case_drift_declared import DECLARED_SINCE
from app.services.ctem.core.system_actor import SYSTEM_ACTOR

logger = logging.getLogger(__name__)

REASON = "a check still proves the exposure: the case was reopened without its issues"


async def reopen_case_issues(db: AsyncSession, case: CtemCase, *, now: datetime) -> int:
    """Reopen the issues of the open *case*; how many. The caller commits."""
    if case.state not in OPEN_STATES:
        return 0
    if not any(left for _d, left in case_check_evidence.added_devices(case.validations, case.remediation_kind, {})):
        return 0
    members = (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars().all()
    closed = await undone_close.closed_issues(db, case)
    if not members or len(closed) != len(members) or any(event.evidence != DECLARED_SINCE for _issue, event in closed):
        return 0
    issues = [issue for issue, _event in closed]
    return undone_close.reopen_issues(db, case, issues, reason=REASON, actor=SYSTEM_ACTOR, now=now)


async def candidates(db: AsyncSession) -> list[uuid.UUID]:
    """The open cases no version closes that hold a failed check."""
    query = select(CtemCase.id).where(
        CtemCase.state.in_(OPEN_STATES),
        CtemCase.remediation_kind.in_(sorted(case_check_evidence.CHECK_KINDS)),
        cast(CtemCase.validations, String).like('%"failed"%'),
        CtemCase.demo.is_(False),
    )
    return list((await db.execute(query)).scalars())


async def run_repair() -> dict[str, int]:
    """Repair every case, one transaction each; a case another writer holds is read again at the next start."""
    from app.core.database import async_session

    out = {"read": 0, "recounted": 0, "repaired": 0, "failed": 0}
    async with async_session() as db:
        ids = await candidates(db)
    for case_id in ids:
        out["read"] += 1
        try:
            async with async_session() as db:
                locked = select(CtemCase).where(CtemCase.id == case_id).with_for_update(skip_locked=True)
                case = (await db.execute(locked)).scalar_one_or_none()
                if case is None:
                    continue
                out["recounted"] += bool((await case_devices.case_devices(db, case)).proven)
                if await reopen_case_issues(db, case, now=datetime.now(UTC)):
                    await db.commit()
                    out["repaired"] += 1
        except Exception:  # one case never stops the others
            logger.warning("CTEM #7484: the issues of case %s are not reopened", case_id, exc_info=True)
            out["failed"] += 1
    if out["read"]:
        logger.info("CTEM #7484: open cases a check proved exposed: %s", out)
    return out


__all__ = ["candidates", "reopen_case_issues", "run_repair"]
