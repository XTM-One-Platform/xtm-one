# SPDX-License-Identifier: Apache-2.0

"""When the attack surface pass runs, and the record of its run."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.surface import attack_surface as ctem_attack_surface


async def scheduled_pass(db: AsyncSession) -> dict[str, Any] | None:
    """The tick's pass on the primary organization when its profile turned it on; ``None`` when off."""
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None:
        return None
    _row, profile = await org_context.current_profile(db, primary.id)  # assets from the records (#1543)
    surface = profile.attack_surface
    if not surface.enabled or not (profile.owned_domains or profile.address_ranges):
        return None
    if not await ctem_attack_surface.pass_due(surface.cadence_hours):
        return None
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    # #3059: a start marker, then the end outcome with its timing and these settings.
    return await ctem_pass_runs.track(
        "attack_surface",
        ctem_pass_runs.attack_surface_settings(profile),
        ctem_attack_surface.run_due_pass(db, primary.id, profile),
    )
