# SPDX-License-Identifier: Apache-2.0

"""Closing a case whose accepted risk is fixed."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.risks import accepted_risk_fixed as ctem_accepted_risk_fixed
from app.services.ctem.scoping import acceptance_restore

logger = logging.getLogger(__name__)


async def not_proven(db: AsyncSession, case: CtemCase, *, now: datetime, inventory: bool = False) -> str | None:
    """Why a case whose members closed keeps its accepted risk, ``None`` when all it covers is proven fixed.

    *inventory*: every device was read on the fix (:func:`left_open`), so no running version is asked again.
    """
    from app.services.ctem.cases.close_hold import source_close_hold

    why = await acceptance_restore.left_open(db, case, now=now, inventory=inventory) or await ctem_accepted_risk_fixed.unproven_closes(db, case)
    return why or (None if inventory else await source_close_hold(db, case, strict=True))


async def resolve(
    db: AsyncSession, case: CtemCase, *, now: datetime, evidence: str, kind: str = ctem_accepted_risk_fixed.FIXED, events: Any = None
) -> None:
    """Resolve *case* as the system, its accepted risk ended with it. The caller holds the row and has the proof."""
    from app.services.ctem.cases import case_topics
    from app.services.ctem.cases.close_cancel import cancel_on_close
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.scoping import case_history, pending_events

    db.add(case_history.transition(case, "resolved", now, evidence=evidence[:500]))
    case.resolution_kind = kind
    await ctem_accepted_risk_fixed.end_entry(db, case, actor=SYSTEM_ACTOR, at=now, evidence=evidence)
    await cancel_on_close(db, case, state="resolved", actor=SYSTEM_ACTOR, actor_kind="system", now=now)
    if events is not None:
        events.add(case_topics.CASE_RESOLVED, pending_events.case_data(case), pending_events.event_id_of(case_topics.CASE_RESOLVED, case, now.isoformat()))
        events.verticals.add(case.vertical)
        events.frame(case, "state", now)


async def close_if_fixed(
    db: AsyncSession,
    case: CtemCase,
    *,
    now: datetime,
    note: str = ctem_accepted_risk_fixed.SWEPT,
    provider: str = "",
    ref: str = "",
    events: Any = None,
) -> bool:
    """Resolve *case* when every member closed and all it was accepted for is proven fixed; whether it did.

    As an open case whose last member its source closed: a passing re-scan reference (*provider*, *ref*, else those of
    a member's signal), then ``resolved``. What holds it is logged, never written: the next sweep reads it again.
    """
    from app.services.ctem.cases import cases as rules
    from app.services.ctem.cases import validation_record
    from app.services.ctem.core.check_results import RESCAN_KIND

    if why := await not_proven(db, case, now=now):
        logger.info("CTEM #6841: case %s keeps its state: %s", case.id, why)
        return False
    if not ref:
        about = select(CtemSignal.source_provider, CtemSignal.source_external_id).where(
            CtemSignal.case_id == case.id, CtemSignal.source_provider != "", CtemSignal.source_external_id != ""
        )
        known = (await db.execute(about.order_by(CtemSignal.last_seen_at.desc()).limit(1))).first()
        provider, ref = known or ("", "")
    if ref:
        await validation_record.record_validation(
            db,
            case,
            provider=provider,
            kind=RESCAN_KIND,
            ref=ref,
            result="passed",
            note=note[:300],
            events=events,
            now=now,
        )
    if case.state != "resolved":
        # No source reference to record, or the same one as before the flaw came back: the proof is the same.
        kind = ctem_accepted_risk_fixed.FIXED if ref else rules.CLOSED_AT_SOURCE_KIND
        await resolve(db, case, now=now, evidence=note, kind=kind, events=events)
    return True
