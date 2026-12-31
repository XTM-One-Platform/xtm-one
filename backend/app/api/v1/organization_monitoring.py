# SPDX-License-Identifier: Apache-2.0

"""The monitoring routes of the Organizations API (#7464), beside ``api/v1/organizations.py``.

``GET /monitoring`` answers the last checked state of every tracked organization and ``GET /{id}/monitoring`` one
state read in OpenCTI now, with the primary assets linked to it (every signed-in user). Administrators turn several
on or off with ``POST /monitoring`` (one by one: ``PATCH /{id}``), count what an organization would bring with
``GET /{id}/monitoring/preview`` and link the primary assets that depend on it with ``PUT /{id}/primary-assets``.
The rules are ``services/organization/monitoring.py``'s.

Mounted before the generic router, as ``/monitoring`` is read before ``/{organization_id}``.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.api.v1.organizations import load_organization
from app.core.database import get_db
from app.models.organization import Organization
from app.models.user import User
from app.services import organizations as orgs
from app.services.organization import monitoring
from app.services.organization import profile as org_context

router = APIRouter()


class MonitoringStatus(BaseModel):
    organization_id: str
    monitoring: str
    #: ``off``, ``connected``, ``unavailable`` (on, a requirement is not met) or ``error``.
    state: Literal["off", "connected", "unavailable", "error"]
    reason_code: str | None
    reason_params: dict[str, str]
    fix_route: str | None
    checked_at: str | None
    #: The requirement that keeps it from being watched, whatever the switch says.
    blocked_by: str | None
    blocked_fix_route: str | None


class MonitoringDetail(MonitoringStatus):
    primary_assets: list[str]
    #: The linked names the inventory does not hold: they link nothing.
    unknown_primary_assets: list[str]
    #: The revision of the profile the links are read from, sent back with a save.
    revision: int | None
    #: The events on the watchlist for want of a link: linking a primary asset decides them again.
    held_events: int


class MonitoringResult(MonitoringStatus):
    name: str
    #: Why it was left as it was, ``None`` when it was switched.
    refused: str | None


class SwitchMonitoringRequest(BaseModel):
    organization_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    monitoring: Literal["off", "on"]


class MonitoringPreview(BaseModel):
    window_days: int
    reports: int
    incidents: int
    #: More incidents than the count reads: the figure is a minimum.
    capped: bool


class LinkPrimaryAssetsRequest(BaseModel):
    primary_assets: list[str] = Field(max_length=50)
    revision: int | None = None


def _told(status: dict[str, Any], user: User) -> dict[str, Any]:
    """*status* as *user* may read it: the source platform's own words are for administrators."""
    return status if user.is_admin else {**status, "reason_params": {}, "fix_route": None, "blocked_fix_route": None}


async def _tracked(db: AsyncSession, organization_id: uuid.UUID) -> Organization:
    organization = await load_organization(db, organization_id)
    if organization.role != "tracked":
        raise HTTPException(status_code=422, detail="monitoring applies to tracked organizations")
    return organization


async def _detail(db: AsyncSession, organization: Organization, user: User) -> MonitoringDetail:
    row = await org_context.current_version(db, organization.id)
    linked = orgs.linked_primary_assets(orgs.parse_tracked_profile(row.profile if row else None))
    known = {" ".join(name.split()).casefold() for name in await monitoring.primary_asset_names(db)}
    held = await monitoring.held_events(db, organization)
    status = await monitoring.live_status(db, organization)
    # What the read found of the trigger is kept for the list.
    await db.commit()
    return MonitoringDetail(
        **_told(status, user),
        primary_assets=linked,
        unknown_primary_assets=[name for name in linked if " ".join(name.split()).casefold() not in known],
        revision=row.revision if row else None,
        held_events=held,
    )


@router.get("/monitoring", response_model=list[MonitoringStatus])
async def list_monitoring(
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> list[MonitoringStatus]:
    """The state of every tracked organization, as last checked."""
    platform = await monitoring.platform_state(db)
    return [
        MonitoringStatus(**_told(monitoring.status_of(o, platform), user))
        for o in await orgs.list_organizations(db)
        if o.role == "tracked"
    ]


@router.post("/monitoring", response_model=list[MonitoringResult])
async def switch_monitoring(
    body: SwitchMonitoringRequest, db: AsyncSession = Depends(get_db), _admin: User = Depends(require_admin)
) -> list[MonitoringResult]:
    """Turn the monitoring of several organizations on or off (administrators); one result each."""
    targets = [await load_organization(db, one) for one in dict.fromkeys(body.organization_ids)]
    results = await monitoring.switch(db, targets, body.monitoring)
    await db.commit()
    return [MonitoringResult(**result) for result in results]


@router.get("/{organization_id}/monitoring", response_model=MonitoringDetail)
async def read_monitoring(
    organization_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> MonitoringDetail:
    """One organization's state, its trigger read in OpenCTI now, and the primary assets linked to it."""
    return await _detail(db, await _tracked(db, organization_id), user)


@router.get("/{organization_id}/monitoring/preview", response_model=MonitoringPreview)
async def preview_monitoring(
    organization_id: uuid.UUID, db: AsyncSession = Depends(get_db), _admin: User = Depends(require_admin)
) -> MonitoringPreview:
    """The reports and incidents that named it in OpenCTI lately, as the trigger would send them (administrators)."""
    organization = await _tracked(db, organization_id)
    try:
        counted = await monitoring.preview(db, organization)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)[:300]) from None
    # Reaching OpenCTI may have given its connection a receiver secret.
    await db.commit()
    return MonitoringPreview(**counted)


@router.put("/{organization_id}/primary-assets", response_model=MonitoringDetail)
async def link_primary_assets(
    organization_id: uuid.UUID,
    body: LinkPrimaryAssetsRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> MonitoringDetail:
    """Set the primary assets that depend on it (administrators); every service of its profile is kept.

    422 names an asset the inventory does not hold, 409 a profile someone saved since.
    """
    organization = await _tracked(db, organization_id)
    row = await org_context.current_version(db, organization.id)
    profile = orgs.parse_tracked_profile(row.profile if row else None)
    allowed = [*await monitoring.primary_asset_names(db), *orgs.linked_primary_assets(profile)]
    known = {" ".join(name.split()).casefold(): name for name in reversed(allowed)}
    unknown = [n for n in body.primary_assets if " ".join(n.split()).casefold() not in known]
    if unknown:
        raise HTTPException(status_code=422, detail=f"not a primary asset of the inventory: {', '.join(unknown)[:300]}")
    names = [known[" ".join(n.split()).casefold()] for n in body.primary_assets]
    try:
        saved = orgs.with_linked_primary_assets(profile, names, organization_name=organization.name)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        if saved != profile:
            await org_context.save_version(
                db,
                saved,
                source="form",
                author_user_id=admin.id,
                organization_id=organization.id,
                expected_revision=body.revision,
            )
        await db.commit()
    except org_context.StaleRevisionError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"{exc} Nothing was saved.") from None
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another save came in at the same time. Reload and save again."
        ) from None
    return await _detail(db, organization, admin)
