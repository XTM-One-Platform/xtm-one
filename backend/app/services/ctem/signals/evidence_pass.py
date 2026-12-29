# SPDX-License-Identifier: Apache-2.0

"""Whether the evidence health pass runs, and on which integration."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

PROVIDER = "opencrq"
#: The states of the pass for one platform: it runs on an integration, an
#: OpenCRQ integration is connected but the pass is off or has none it can pick,
#: or no OpenCRQ integration is connected.
PASS_ON, PASS_OFF, PASS_NONE = "on", "off", "none"


def resolve_pass(settings: Any, connected: Any) -> tuple[str, str]:
    """``(state, integration id)`` of the pass for the connected OpenCRQ integration ids *connected*.

    One rule for the signal sources badge (``ctem_signal_sources.bound_sources``)
    and the tick (:func:`scheduled_pass`), so the badge never reads Connected
    when the pass would skip:

    - no OpenCRQ integration connected: ``none``;
    - turned off by an administrator (``enabled`` false with an integration
      declared): ``off``;
    - an integration declared: ``on`` when it is connected, else ``off``
      (never another one picked silently);
    - none declared and ``enabled`` unset (or the legacy stored default, false
      with none declared): ``on`` on the single connected integration, ``off``
      when several are connected and none is declared.
    """
    ids = sorted({str(i) for i in connected or () if i})
    if not ids:
        return PASS_NONE, ""
    declared = (getattr(settings, "integration", "") or "").strip()
    if getattr(settings, "enabled", None) is False and declared:
        return PASS_OFF, ""
    if declared:
        return (PASS_ON, declared) if declared in ids else (PASS_OFF, "")
    return (PASS_ON, ids[0]) if len(ids) == 1 else (PASS_OFF, "")


async def run_as_refusal(db: AsyncSession, settings: Any, integration_id: str) -> str | None:
    """Why the picked run-as user cannot read *integration_id*, or ``None`` (none picked, or it can; #2739)."""
    from app.services import module_run_as

    run_as = (getattr(settings, "run_as_user_id", None) or "").strip()
    if not run_as or not integration_id:
        return None
    return await module_run_as.integration_refusal(db, run_as, integration_id)


async def connected_integration_ids(db: AsyncSession) -> list[str]:
    """The ids of the connected OpenCRQ integrations of the platform (the pass is organization-wide)."""
    from sqlalchemy import select

    from app.models.integration import Integration

    rows = (
        await db.execute(
            select(Integration.id).where(Integration.provider == PROVIDER, Integration.status == "connected")
        )
    ).scalars()
    return [str(i) for i in rows]
