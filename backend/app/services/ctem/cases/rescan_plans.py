# SPDX-License-Identifier: Apache-2.0

"""Attaching rescan plans to cases."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.openaev import asset_reads
from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.cases import openaev_events
from app.services.ctem.scoping import exposure_rescan as ctem_exposure_rescan
from app.services.ctem.scoping import openaev_injects


async def _identity_reader(integration_id: str, method: str, path: str, body: Any) -> Any:
    """One OpenAEV read with the first identity OpenAEV accepts (#4292 reader); ``None`` when unread.

    #4558: it read with the owner's credential through a helper #4292 removed, so every
    coverage read failed on an import error and no case got its covering scan.
    """
    found = await openaev_events._read_object(integration_id, path, method=method, body=body)
    return None if found is openaev_injects.GONE else found


async def attach_rescan_plans(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
    batch: int = ctem_exposure_rescan.BATCH,
    reader: asset_reads.Reader | None = None,
    integration_ids: list[str] | None = None,
) -> int:
    """Link the open exposure cases with no scenario reference to the OpenAEV scan covering their host.

    Pages through the open ``close_exposure`` cases (newest first), skips the ones already
    naming a scenario and the ones found uncovered within :data:`RECHECK_AFTER`, reads OpenAEV
    for at most *batch* cases and writes the plan of :func:`plan_case` with one ``note`` event
    each. Stops before the next case past *deadline*. How many cases were planned. The caller
    commits.
    """
    now = now or datetime.now(UTC)
    reader = reader or _identity_reader
    integrations = (
        integration_ids if integration_ids is not None else await ctem_exposure_rescan._openaev_integrations(db)
    )
    if not integrations:
        return 0
    ctem_exposure_rescan._forget_aged_checks()
    planned = 0
    tried = 0
    page = batch * 5
    offset = 0
    while tried < batch:
        cases = (
            (
                await db.execute(
                    select(CtemCase)
                    .where(
                        CtemCase.remediation_kind == ctem_exposure_rescan.CLOSE_EXPOSURE,
                        CtemCase.state.in_(OPEN_STATES),
                        CtemCase.demo.is_(False),
                    )
                    .order_by(CtemCase.created_at.desc(), CtemCase.id)
                    .offset(offset)
                    .limit(page)
                )
            )
            .scalars()
            .all()
        )
        for case in cases:
            if tried >= batch or (deadline is not None and time.monotonic() >= deadline):
                return planned
            outcome = await ctem_exposure_rescan._plan_one(db, case, integrations, reader, now)
            if outcome is None:
                continue
            tried += 1
            planned += int(outcome)
        if len(cases) < page:
            break
        offset += page
    return planned
