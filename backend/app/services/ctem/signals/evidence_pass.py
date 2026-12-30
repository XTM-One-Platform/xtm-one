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
#: #7326: the evidence fields of the OpenCRQ tenant a signal was read in: its id always, its name only when
#: the account reads several, so that two tenants never share a case and a single one keeps the cases it has.
TENANT_ID, TENANT_NAME = "opencrq_tenant_id", "opencrq_tenant"
#: The last pass's outcome, kept for the reads (:func:`last_outcome`).
LAST_KEY = "ctem:evidence-health:last"


def resolve_pass(settings: Any, connected: Any) -> tuple[str, str]:
    """``(state, integration id)`` of the pass for the connected OpenCRQ integration ids *connected*.

    One rule for the signal sources badge (``signal_sources.bound_sources``)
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


def read_with(settings: Any, integration_id: str) -> dict[str, str]:
    """What a pass reads with: its integration and its run-as user. An outcome holds it, to tell when it changed (pure)."""
    return {"integration": integration_id, "run_as": (getattr(settings, "run_as_user_id", None) or "").strip()}


async def last_outcome() -> dict[str, Any] | None:
    """The last pass's outcome (``at``, ``recorded``, ``new``, ``by_state``, or ``skipped``), or ``None``."""
    try:
        import json

        from app.core.redis import redis_client

        raw = await (await redis_client()).get(LAST_KEY)
        value = json.loads(raw) if raw else None
    except Exception:
        return None
    return value if isinstance(value, dict) else None


async def unread(settings: Any, integration_id: str) -> dict[str, Any] | None:
    """#7326: the last outcome when that pass could not read OpenCRQ, whole or in part, else ``None``.

    Its reason is ``unread``. An outcome of another integration or run-as user says nothing of this one.
    """
    outcome = await last_outcome()
    if outcome is None or not outcome.get("unread"):
        return None
    return outcome if outcome.get("read_with") == read_with(settings, integration_id) else None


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
