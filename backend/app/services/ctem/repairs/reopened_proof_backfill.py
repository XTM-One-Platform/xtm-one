# SPDX-License-Identifier: Apache-2.0

"""Mark the passes of the open cases a build before #7343 reopened, as a reopening marks them since.

It writes the ``before_reopening`` mark on the validations of the case and nothing else: no state, no event, no run.
A pass already marked, or recorded since the last reopening, is left as it is, so a second run writes nothing.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_asset_table, pass_coverage, sighting_reopen
from app.services.ctem.cases.case_asset_retire import HEAL_REASON
from app.services.ctem.core import reopened_proof
from app.services.ctem.core.check_results import BEFORE_REOPENING
from app.services.ctem.scoping.case_history import PROVEN_STATES
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

logger = logging.getLogger(__name__)


async def _about(db: AsyncSession, case: CtemCase, reopening: CtemCaseEvent) -> set[str] | None:
    """The names of the devices *reopening* was about, ``None`` when it was about the whole case."""
    lead, _, listed = str(reopening.reason or "").partition(": ")
    if lead == sighting_reopen.LISTED_AGAIN:
        return {name.split(" and ")[0] for name in listed.split(", ")}
    at = reopening.at.isoformat()
    for entry in case.validations or []:
        if isinstance(entry, Mapping) and entry.get("result") == "failed" and entry.get("at") == at:
            devices = await case_asset_table.device_rows(db, case) or []
            named = await case_asset_table.named_by(db, case.organization_id, devices, entry)
            return {n for d in devices if d.name in named for n in (d.name, *d.names)} or None
    members = select(CtemCaseEvent.issue).where(
        CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "issue_reopened", CtemCaseEvent.at == reopening.at
    )
    issues = [str(i or "").partition(":") for i in (await db.execute(members)).scalars()]
    if not issues or any(source != SIGNAL_SOURCE for source, _sep, _id in issues):
        return None
    return await case_asset_table.names_of_signals(db, case, {external_id for _source, _sep, external_id in issues})


async def mark_case(db: AsyncSession, case: CtemCase) -> bool:
    """Mark the passes of the open *case* recorded before its last reopening; whether one was. The caller commits."""
    if case.state not in OPEN_STATES:
        return False
    unmarked = [
        v
        for v in case.validations or []
        if pass_coverage.proves(v, mitigation=True) and not v.get(BEFORE_REOPENING) and v.get("at")
    ]
    if not unmarked:
        return False
    last = (
        select(CtemCaseEvent)
        .where(
            CtemCaseEvent.case_id == case.id,
            CtemCaseEvent.kind == "state",
            CtemCaseEvent.from_value.in_(PROVEN_STATES),
            CtemCaseEvent.to_value.in_(OPEN_STATES),
            CtemCaseEvent.reason.is_distinct_from(HEAL_REASON),
        )
        .order_by(CtemCaseEvent.at.desc())
        .limit(1)
    )
    reopening = (await db.execute(last)).scalars().first()
    if reopening is None:
        return False
    at = reopening.at.isoformat()
    old = [v for v in unmarked if str(v["at"]) < at]
    if not old:
        return False
    mark = reopened_proof.mark(reopening.at, await _about(db, case, reopening))
    marked: list[Any] = []
    for entry in case.validations or []:
        marked += reopened_proof.overrule([entry], mark) if any(entry is v for v in old) else [entry]
    case.validations = marked
    return True


async def candidates(db: AsyncSession) -> list[uuid.UUID]:
    """The open cases that hold a pass."""
    query = select(CtemCase.id).where(
        CtemCase.state.in_(OPEN_STATES),
        cast(CtemCase.validations, String).like('%"result": "%'),
        CtemCase.demo.is_(False),
    )
    return list((await db.execute(query)).scalars())


async def run_repair() -> dict[str, int]:
    """Mark every case, one transaction each; a case another writer holds is read again at the next start."""
    from app.core.database import async_session

    out = {"read": 0, "marked": 0, "failed": 0}
    async with async_session() as db:
        ids = await candidates(db)
    for case_id in ids:
        out["read"] += 1
        try:
            async with async_session() as db:
                locked = select(CtemCase).where(CtemCase.id == case_id).with_for_update(skip_locked=True)
                case = (await db.execute(locked)).scalar_one_or_none()
                if case is not None and await mark_case(db, case):
                    await db.commit()
                    out["marked"] += 1
        except Exception:  # one case never stops the others
            logger.warning("CTEM #7343: the passes of case %s are not marked", case_id, exc_info=True)
            out["failed"] += 1
    if out["marked"] or out["failed"]:
        logger.info("CTEM #7343: passes recorded before a reopening: %s", out)
    return out


__all__ = ["candidates", "mark_case", "run_repair"]
