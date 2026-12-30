# SPDX-License-Identifier: Apache-2.0

"""When the evidence health pass runs, and the record of its run."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.signals import evidence_pass
from app.services.ctem.sources import evidence_health as ctem_evidence_health


async def scheduled_pass(db: AsyncSession, *, deadline: float | None = None) -> dict[str, Any] | None:
    """The tick's pass on the primary organization; ``None`` when off (``evidence_pass.resolve_pass``).

    #4056: *deadline* (``time.monotonic()``) is the background pass budget: the pass stops there,
    keeps its cursor and gives the slot back, and the next tick goes on from the cursor.

    A declared integration is read as declared (:func:`~app.services.ctem.sources.evidence_health.readers_for` checks it);
    with none declared, the connected OpenCRQ integrations decide. With no OpenCRQ connected at all nothing runs
    and nothing is said: OpenCRQ is optional (#7326). The run's start, end,
    duration, settings and state are kept by ``pass_runs.track`` (#3059).
    """
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None:
        return None
    row = await org_context.current_version(db, primary.id)
    profile = await org_context.settings_profile(db, row)
    settings = profile.evidence_health
    declared = (settings.integration or "").strip()
    if settings.enabled is False and declared:
        return None
    state, picked = evidence_pass.resolve_pass(settings, await evidence_pass.connected_integration_ids(db))
    if state == evidence_pass.PASS_NONE or (state == evidence_pass.PASS_OFF and not declared):
        return None
    settings = settings.model_copy(update={"integration": declared or picked})
    profile = profile.model_copy(update={"evidence_health": settings})
    await ctem_evidence_health.free_slot_on_change(settings)
    if not await ctem_evidence_health.pass_due(settings.cadence_hours):
        return None

    # #3059: a start marker, then the end outcome with its timing and these settings.
    return await ctem_pass_runs.track(
        "evidence_health",
        ctem_pass_runs.evidence_health_settings(settings),
        ctem_evidence_health.run_due_pass(db, primary.id, profile, settings, deadline=deadline),
    )
