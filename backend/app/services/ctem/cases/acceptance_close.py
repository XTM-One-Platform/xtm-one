# SPDX-License-Identifier: Apache-2.0

"""The pass that closes the acceptances with nothing left open."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import acceptance_settle
from app.services.ctem.risks import accepted_risk_fixed as ctem_accepted_risk_fixed

if TYPE_CHECKING:
    from app.services.ctem.core.sweep_round import PassRun

logger = logging.getLogger(__name__)


async def close_fixed_acceptances(
    db: AsyncSession,
    *,
    events: Any = None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: PassRun | None = None,
) -> int:
    """Resolve the accepted cases with nothing left open; how many. The caller commits and publishes *events*.

    With *deadline* (a ``time.monotonic()`` value) the pass stops before the next case past it. *run* (#6914) says
    after which case to start and is told where the pass stopped.
    """
    from app.services.ctem.core.deadline import past_deadline
    from app.services.ctem.core.sweep_round import PassRun, cases_left
    from app.services.ctem.scoping import open_cases

    now = now or datetime.now(UTC)
    run = run or PassRun()
    resolved = 0
    while ids := await ctem_accepted_risk_fixed._batch(db, run.after):
        for case_id in ids:
            if past_deadline(deadline):
                run.cut = True
                logger.info(
                    "CTEM #6841: the sweep reached its deadline; %d accepted case(s) left wait for the next one",
                    await cases_left(db, ctem_accepted_risk_fixed._nothing_open(run.after), CtemCase.id),
                )
                return resolved
            run.after = case_id
            try:
                async with db.begin_nested():
                    case = await open_cases.locked_case(db, case_id)
                    if case is None or case.state not in (ctem_accepted_risk_fixed.ACCEPTED, "new"):
                        continue
                    if case.state == "new" and not await ctem_accepted_risk_fixed._left_alone(db, case):
                        continue
                    resolved += int(await acceptance_settle.close_if_fixed(db, case, now=now, events=events))
            except Exception:  # one case never stops the pass
                logger.warning("CTEM #6841: accepted case %s not read", case_id, exc_info=True)
        if len(ids) < ctem_accepted_risk_fixed.PASS_BATCH:
            break
    await ctem_accepted_risk_fixed.wake_returned(db, now=now)
    return resolved
