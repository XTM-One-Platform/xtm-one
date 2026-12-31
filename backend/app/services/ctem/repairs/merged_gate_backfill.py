# SPDX-License-Identifier: Apache-2.0

"""End the gate waits a merge or a fold left open on a card that had ended, before #7441.

``merged_gates.orphan_waits`` says which: only a wait whose card is found, ended, on a case merged into this one, or
superseded by a fold. It writes the end of the wait, dated when the card ended, and nothing else: no state, no
decision, no run, no notification. A wait it ended is open no more, so a second run writes nothing.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import ColumnElement, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_fold, gate_answers, merged_gates
from app.services.ctem.scoping import case_history, commit_events

logger = logging.getLogger(__name__)

#: The cases read at a time.
BATCH = 200


async def candidates(db: AsyncSession, after: uuid.UUID | None = None) -> list[uuid.UUID]:
    """The next open cases, by id, with a gate that waited and a case merged in or a fold that superseded a card."""

    def has(kind: str, value: str | None = None) -> ColumnElement[bool]:
        found = exists().where(CtemCaseEvent.case_id == CtemCase.id, CtemCaseEvent.kind == kind)
        return found.where(CtemCaseEvent.to_value == value) if value else found

    query = (
        select(CtemCase.id)
        .where(
            CtemCase.state.in_(OPEN_STATES),
            CtemCase.demo.is_(False),
            has("gate", "waited"),
            or_(has("merge"), has("loop_requested")),
        )
        .order_by(CtemCase.id)
        .limit(BATCH)
    )
    if after is not None:
        query = query.where(CtemCase.id > after)
    return list((await db.execute(query)).scalars())


async def end_waits(db: AsyncSession, case: CtemCase) -> int:
    """End the orphan waits of the open *case*; how many. The caller commits."""
    events = (await case_history.events_of(db, [case.id])).get(case.id, [])
    cards = await merged_gates.cards_of(db, [case.id, *merged_gates.merged_ids(events)])
    count = 0
    for found in merged_gates.orphan_waits(events, cards, case.id, case_fold.SUPERSEDED_DECISION_RESULT):
        if found.gate == merged_gates.REVIEW_GATE and await merged_gates.draft_card_open(db, case.id):
            continue
        at = found.card.completed_at or found.waits[-1].at
        db.add(
            gate_answers.end_waits(
                case, found.waits, gate_answers.utc(at), evidence=found.evidence, work_item_id=found.card.id
            )
        )
        count += len(found.waits)
    return count


async def run_repair() -> dict[str, int]:
    """Correct every case, one transaction each; a case another writer holds is read again at the next start."""
    from app.core.database import async_session

    out = {"read": 0, "ended": 0, "failed": 0}
    after: uuid.UUID | None = None
    while True:
        async with async_session() as db:
            ids = await candidates(db, after)
        for case_id in ids:
            out["read"] += 1
            try:
                async with async_session() as db:
                    locked = select(CtemCase).where(CtemCase.id == case_id).with_for_update(skip_locked=True)
                    case = (await db.execute(locked)).scalar_one_or_none()
                    if case is None or case.state not in OPEN_STATES:
                        continue
                    ended = await end_waits(db, case)
                    if ended:
                        # The cached lists are dropped, nothing is announced.
                        commit_events.on_commit(db).verticals.add(case.vertical)
                        await db.commit()
                        out["ended"] += ended
            except Exception:  # one case never stops the others
                logger.warning("CTEM #7441: the waits of case %s are not corrected", case_id, exc_info=True)
                out["failed"] += 1
        if len(ids) < BATCH:
            break
        after = ids[-1]
    if out["ended"] or out["failed"]:
        logger.info("CTEM #7441: waits on a decision a merge had ended: %s", out)
    return out


__all__ = ["candidates", "end_waits", "run_repair"]
