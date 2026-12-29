# SPDX-License-Identifier: Apache-2.0

"""When the inventory staleness pass runs, and the record of its run."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness


async def scheduled_pass(db: AsyncSession, *, deadline: float | None = None) -> dict[str, Any] | None:
    """The daily evaluation on the primary organization; ``None`` when not due or no organization.

    *deadline* (``time.monotonic()``) is the background pass budget: the evaluation stops there and the
    next tick resumes it (#3578).
    """
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None or not await ctem_inventory_staleness.pass_due():
        return None
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    try:
        _row, profile = await org_context.current_profile(db, primary.id)
    except Exception:
        await ctem_inventory_staleness.release_pass_slot()
        raise
    # #3059: a start marker, then the end outcome with its timing and these settings.
    return await ctem_pass_runs.track(
        "inventory_staleness",
        ctem_pass_runs.inventory_staleness_settings(profile),
        ctem_inventory_staleness.run_due_pass(db, primary.id, profile, deadline=deadline),
    )
