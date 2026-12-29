# SPDX-License-Identifier: Apache-2.0

"""The titles of the attack surface drift cases."""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.services.ctem.cases import patch_case_title, title_author
from app.services.ctem.core import system_actor
from app.services.ctem.scoping import exposure_title as ctem_exposure_title

if TYPE_CHECKING:
    from app.services.ctem.core.sweep_round import PassRun
    from app.services.ctem.scoping.pending_events import PendingEvents

logger = logging.getLogger(__name__)


async def _replaceable(db: AsyncSession, case: CtemCase, recognised: bool) -> bool:
    """Whether the title *case* carries is the platform's: built from the signal, or written by this module."""
    if recognised:
        return not await title_author.title_set_by_someone(db, case)
    event = CtemCaseEvent
    query = (
        select(event.actor, event.to_value, event.reason)
        .where(event.case_id == case.id, event.kind == "title")
        .order_by(event.at.desc())
        .limit(1)
    )
    last = (await db.execute(query)).first()
    return last is not None and tuple(last) == (system_actor.SYSTEM_ACTOR, case.title, ctem_exposure_title.RETITLED)


async def retitle_drift_case(db: AsyncSession, case: CtemCase, *, now: datetime | None = None) -> bool:
    """Bring the title of *case* to what its checks read; whether it changed. Never raises. The caller commits."""
    if (
        case.remediation_kind != ctem_exposure_title.CLOSE_EXPOSURE
        or getattr(case, "trigger_path", None) != ctem_exposure_title.DRIFT_PATH
    ):
        return False
    if case.state not in OPEN_STATES:
        return False
    try:
        await db.flush()
        async with db.begin_nested():
            signals = (await ctem_exposure_title._signals_of(db, [case.id])).get(case.id, [])
            wanted = ctem_exposure_title._wanted(case, signals, await ctem_exposure_title._found_ports(db, signals))
            if wanted is None or not await _replaceable(db, case, wanted[1]):
                return False
            return await patch_case_title.set_case_title(
                db,
                case,
                wanted[0],
                actor=system_actor.SYSTEM_ACTOR,
                reason=ctem_exposure_title.RETITLED,
                now=now or datetime.now(UTC),
            )
    except Exception:
        logger.warning("CTEM case %s: its title was not brought to what was read", case.id, exc_info=True)
        return False


async def retitle_open_drift_cases(
    db: AsyncSession,
    *,
    vertical: str,
    events: PendingEvents | None = None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: PassRun | None = None,
) -> int:
    """The sweep's pass: bring the open cases still carrying a platform title to what was read; how many changed.

    A few reads whatever the number of cases, then one lock per title to change. With *deadline* it stops before the
    next one, each committed, and says so to *run* (#6914): what is left is changed by the next pass. A case another
    writer holds is skipped.
    """
    now = now or datetime.now(UTC)
    rows = await db.execute(
        select(CtemCase).where(
            CtemCase.vertical == vertical,
            CtemCase.state.in_(OPEN_STATES),
            CtemCase.demo.is_(False),
            CtemCase.remediation_kind == ctem_exposure_title.CLOSE_EXPOSURE,
            CtemCase.trigger_path == ctem_exposure_title.DRIFT_PATH,
            or_(*(CtemCase.title.startswith(lead, autoescape=True) for lead in ctem_exposure_title._LEADS)),
        )
    )
    cases = list(rows.scalars())
    if not cases:
        return 0
    signals = await ctem_exposure_title._signals_of(db, [c.id for c in cases])
    ports = await ctem_exposure_title._found_ports(db, [s for own in signals.values() for s in own])
    wanted = {
        c.id: found
        for c in cases
        if (found := ctem_exposure_title._wanted(c, signals.get(c.id, []), ports)) is not None
    }
    # A title not built from the signal is ours only when this module's own event wrote it: read once for all.
    unsure = {c.id: c.title for c in cases if c.id in wanted and not wanted[c.id][1]}
    ours: set[uuid.UUID] = set()
    ids = list(unsure)
    for start in range(0, len(ids), ctem_exposure_title.CHUNK):
        written = await db.execute(
            select(CtemCaseEvent.case_id, CtemCaseEvent.to_value).where(
                CtemCaseEvent.case_id.in_(ids[start : start + ctem_exposure_title.CHUNK]),
                CtemCaseEvent.kind == "title",
                CtemCaseEvent.reason == ctem_exposure_title.RETITLED,
            )
        )
        ours |= {case_id for case_id, title in written.all() if unsure[case_id] == title}
    waiting = [case_id for case_id, (_title, recognised) in wanted.items() if recognised or case_id in ours]
    changed = 0
    for case_id in waiting:
        if deadline is not None and time.monotonic() >= deadline:
            if run is not None:
                run.cut = True
            break
        locked = select(CtemCase).where(CtemCase.id == case_id, CtemCase.state.in_(OPEN_STATES))
        locked = locked.with_for_update(skip_locked=True).execution_options(populate_existing=True)
        held = (await db.execute(locked)).scalar_one_or_none()
        if held is None or not await retitle_drift_case(db, held, now=now):
            continue
        changed += 1
        if events is not None:
            events.verticals.add(held.vertical)
            events.frame(held, "title", now)
        if deadline is not None:
            await db.commit()
    return changed
