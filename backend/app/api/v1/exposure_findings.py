# SPDX-License-Identifier: Apache-2.0

"""Exposure findings API (#4642): read the findings each source read, switch an integration's intake.

XTM One mode only, administrators only, no model call. ``GET /`` pages the
findings newest sighting first with the filter the distributors' preview uses
(``services/exposure_findings.FindingFilter``); ``GET /intake`` lists each
integration's intake switch; ``PUT /intake/{integration_id}`` switches it. The
CTEM routing (``/ctem-signals/sources``) is unchanged and separate. The design:
``dev-docs/exposure-findings.md``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.core.config import settings
from app.core.database import get_db
from app.models.exposure_finding import FINDING_KINDS, FINDING_STATES
from app.models.user import User
from app.services import exposure_findings as findings
from app.services.organizations import get_primary

router = APIRouter()

FindingKind = Literal[FINDING_KINDS]  # type: ignore[valid-type]
FindingState = Literal[FINDING_STATES]  # type: ignore[valid-type]


def _require_xtm_one() -> None:
    if settings.is_copilot_like:
        raise HTTPException(status_code=404, detail="Exposure findings are only available in XTM One mode")


async def _organization_id(db: AsyncSession) -> uuid.UUID:
    primary = await get_primary(db)
    if primary is None:
        raise HTTPException(status_code=404, detail="No organization set up yet")
    return primary.id


@router.get("")
async def list_exposure_findings(
    provider: list[str] = Query(default=[], description="Source providers (tenable, defender...)"),
    integration_id: list[str] = Query(default=[], description="Integrations that read them"),
    kind: list[FindingKind] = Query(default=[]),
    state: list[FindingState] = Query(default=["open"]),
    severity: list[str] = Query(default=[]),
    kev: bool | None = None,
    min_cvss: float | None = Query(default=None, ge=0, le=10),
    min_epss: float | None = Query(default=None, ge=0, le=1),
    stable_assets_only: bool = False,
    seen_since: datetime | None = None,
    q: str = Query(default="", max_length=100),
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = Query(default=None, max_length=120),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """One page of the organization's exposure findings, newest sighting first, with the total and next cursor."""
    _require_xtm_one()
    try:
        after = findings.parse_cursor(cursor)
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed cursor") from None
    flt = findings.FindingFilter(
        providers=tuple(provider),
        integration_ids=tuple(integration_id),
        kinds=tuple(kind),
        states=tuple(state),
        severities=tuple(severity),
        kev=kev,
        min_cvss=min_cvss,
        min_epss=min_epss,
        stable_assets_only=stable_assets_only,
        seen_since=seen_since,
        query=q.strip(),
    )
    return await findings.list_findings(db, await _organization_id(db), flt, limit=limit, cursor=after)


class IntakeSwitch(BaseModel):
    enabled: bool


@router.get("/intake")
async def list_exposure_intake(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Each integration of a finding source: its intake switch (on without a stored row), its status, the kinds of
    finding and the trigger paths its provider feeds, its open findings seen in 30 days and its last sighting (#4640)."""
    _require_xtm_one()
    from app.models.integration import Integration
    from app.services.ctem_signal_sources import PATH_SOURCES

    kinds: dict[str, set[str]] = {}
    paths: dict[str, set[str]] = {}
    for path, sources in PATH_SOURCES.items():
        for s in sources:
            paths.setdefault(s.provider, set()).add(path)
            if path in findings.PATH_KINDS:
                kinds.setdefault(s.provider, set()).add(findings.PATH_KINDS[path])
    rows = (
        await db.execute(
            select(Integration.id, Integration.provider, Integration.name, Integration.status).where(
                Integration.provider.in_(sorted(paths))
            )
        )
    ).all()
    states = await findings.intake_states(db)
    primary = await get_primary(db)
    counts = await findings.intake_counts(db, primary.id) if primary is not None else {}
    out = []
    for iid, prov, name, status in rows:
        seen = counts.get(str(iid).lower(), {})
        out.append(
            {
                "integration_id": str(iid),
                "provider": prov,
                "name": name,
                "status": str(status or ""),
                "enabled": states.get(str(iid).lower(), True),
                "kinds": sorted(kinds.get(prov, ())),
                "paths": sorted(paths.get(prov, ())),
                "findings_30d": seen.get("findings_30d", 0),
                "last_seen_at": seen.get("last_seen_at"),
            }
        )
    return {"integrations": out}


@router.put("/intake/{integration_id}")
async def set_exposure_intake(
    integration_id: uuid.UUID,
    body: IntakeSwitch,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Switch one integration's intake: off, it is never read and its deliveries keep nothing."""
    _require_xtm_one()
    from app.models.integration import Integration

    integration = await db.get(Integration, integration_id)
    if integration is None:
        raise HTTPException(status_code=404, detail="Integration not found")
    out = await findings.set_intake(
        db, integration_id, provider=str(integration.provider), enabled=body.enabled, actor=str(user.id)
    )
    await db.commit()
    return out


# ── destinations (#4645, distribution S5) ─────────────────────────────────


@router.get("/destinations")
async def list_exposure_destinations(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Each outbound sync that pushes findings: its state (ok, error, never run, or not supported by its module),
    the counts of its last run, its last good push and the sources purged from it."""
    _require_xtm_one()
    from app.models.organization_context import OrganizationContextSync
    from app.services import exposure_distribution as distribution

    rows = (
        (await db.execute(select(OrganizationContextSync).where(OrganizationContextSync.direction == "outbound")))
        .scalars()
        .all()
    )
    return {
        "destinations": [distribution.destination_view(r) for r in rows if distribution.is_destination(r)],
        "not_supported_text": distribution.NOT_SUPPORTED,
    }


class PurgeSource(BaseModel):
    provider: str = Field(min_length=1, max_length=40)


async def _destination_or_404(db: AsyncSession, sync_id: uuid.UUID) -> Any:
    from app.models.organization_context import OrganizationContextSync
    from app.services import exposure_distribution as distribution

    row = await db.get(OrganizationContextSync, sync_id)
    if row is None or not distribution.is_destination(row):
        raise HTTPException(status_code=404, detail="Destination not found")
    return row


@router.post("/destinations/{sync_id}/purge")
async def purge_exposure_source(
    sync_id: uuid.UUID,
    body: PurgeSource,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Withdraw from one destination everything one source pushed: the source leaves the destination's filters,
    so its next run withdraws what it pushed for that source. The purge stays until the source is restored."""
    _require_xtm_one()
    from app.services import exposure_distribution as distribution
    from app.services.audit import log_audit

    row = await _destination_or_404(db, sync_id)
    row.filters = distribution.with_purged(row.filters, body.provider)
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="organization_context_sync",
        entity_id=row.id,
        entity_name=f"{row.section} to {row.source}",
        summary=f"Purged the findings of {body.provider.strip().lower()} from {row.source}"[:500],
    )
    await db.commit()
    return distribution.destination_view(row)


@router.post("/destinations/{sync_id}/restore")
async def restore_exposure_source(
    sync_id: uuid.UUID,
    body: PurgeSource,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Let a purged source's findings reach the destination again from its next run."""
    _require_xtm_one()
    from app.services import exposure_distribution as distribution
    from app.services.audit import log_audit

    row = await _destination_or_404(db, sync_id)
    row.filters = distribution.with_restored(row.filters, body.provider)
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="organization_context_sync",
        entity_id=row.id,
        entity_name=f"{row.section} to {row.source}",
        summary=f"Restored the findings of {body.provider.strip().lower()} to {row.source}"[:500],
    )
    await db.commit()
    return distribution.destination_view(row)
