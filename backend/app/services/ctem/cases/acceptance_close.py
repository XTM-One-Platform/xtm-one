# SPDX-License-Identifier: Apache-2.0

"""The pass that closes the acceptances with nothing left open."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import acceptance_settle
from app.services.ctem.core import batched_reads, sweep_round
from app.services.ctem.core import deadline as ctem_deadline
from app.services.ctem.risks import accepted_risk_fixed as ctem_accepted_risk_fixed
from app.services.ctem.scoping import open_cases

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


async def close_fixed_acceptances(
    db: AsyncSession,
    *,
    events: Any = None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: sweep_round.PassRun | None = None,
) -> int:
    """Resolve the accepted cases with nothing left open; how many. The caller commits and publishes *events*.

    With *deadline* (a ``time.monotonic()`` value) the pass stops before the next case past it. *run* (#6914) says
    after which case to start and is told where the pass stopped.

    #7486: the cases are first read together (:func:`_keeps_its_state`). One that keeps its state costs no statement of
    its own; any other is read again on its own, locked.
    """
    now = now or datetime.now(UTC)
    run = run or sweep_round.PassRun()
    resolved = 0
    while ids := await ctem_accepted_risk_fixed._batch(db, run.after):
        idle: dict[uuid.UUID, bool] = {}
        for position, case_id in enumerate(ids):
            # The first case of a batch is decided whatever its reads took, so a pass always goes on.
            first = case_id not in idle and not ctem_deadline.past_deadline(deadline)
            if first:
                ahead = await batched_reads.next_batch(db, ids[position:])
                works = [partial(_keeps_its_state, case_id=i, now=now) for i in ahead]
                idle |= dict(zip(ahead, await batched_reads.idle(db, works, deadline=deadline), strict=True))
            if idle.get(case_id):
                run.after = case_id
                continue
            if not first and ctem_deadline.past_deadline(deadline):
                run.cut = True
                logger.info(
                    "CTEM #6841: the sweep reached its deadline; %d accepted case(s) left wait for the next one",
                    await sweep_round.cases_left(db, ctem_accepted_risk_fixed._nothing_open(run.after), CtemCase.id),
                )
                return resolved
            run.after = case_id
            try:
                async with db.begin_nested():
                    case = await open_cases.locked_case(db, case_id)
                    if case is None or not await _in_the_pass(db, case):
                        continue
                    resolved += int(await acceptance_settle.close_if_fixed(db, case, now=now, events=events))
            except Exception:  # one case never stops the pass
                logger.warning("CTEM #6841: accepted case %s not read", case_id, exc_info=True)
        if len(ids) < ctem_accepted_risk_fixed.PASS_BATCH:
            break
    await ctem_accepted_risk_fixed.wake_returned(db, now=now)
    return resolved


async def _in_the_pass(db: AsyncSession, case: CtemCase) -> bool:
    """Whether *case* is accepted, or back to ``new`` at its end date with nobody at work on it since."""
    if case.state == "new":
        return await ctem_accepted_risk_fixed._left_alone(db, case)
    return bool(case.state == ctem_accepted_risk_fixed.ACCEPTED)


async def _keeps_its_state(db: AsyncSession, *, case_id: uuid.UUID, now: datetime) -> None:
    """End when the pass has nothing to write on the case, on the reads of a batch; raise when it has."""
    case = await db.get(CtemCase, case_id)
    if case is None or not await _in_the_pass(db, case):
        return
    if await acceptance_settle.not_proven(db, case, now=now) is None:
        raise batched_reads.NotReadOnlyError
