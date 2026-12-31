# SPDX-License-Identifier: Apache-2.0

"""Organizations API (#9157, slice M1): the primary organization and the tracked ones.

``GET /api/v1/organizations`` lists them (every signed-in user, the primary
first); ``POST`` adds a tracked organization, ``PATCH /{id}`` edits it and
``POST /{id}/archive`` archives it (administrators). Each organization's
profile is ``GET`` / ``PUT /{id}/context`` with the sources of
``/api/v1/organization``, which stays and answers the primary.
A tracked organization starts with monitoring ``off``; ``PATCH`` turns it on
and off (``dev-docs/ctem-fleets.md`` section 9.7), and what else concerns it
is ``api/v1/organization_monitoring.py``. The rules are
``services/organizations.py``'s.

The link of an organization to OpenCTI and what is read there are the routes
of ``api/v1/organization_opencti.py``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.core.database import get_db
from app.models.organization import MODULE_LINKS, Organization
from app.models.user import User
from app.services import organizations as orgs
from app.services.organization import monitoring as org_monitoring
from app.services.organization import profile as org_context

router = APIRouter()

Relationship = Literal["provider", "customer", "partner", "subsidiary"]
Criticality = Literal["low", "medium", "high", "critical"]


class OrganizationResponse(BaseModel):
    id: str
    name: str
    role: str
    relationship: str | None
    criticality: str
    opencti_organization_id: str | None
    monitoring: str
    daily_run_cap: int = 5
    created_at: datetime
    archived_at: datetime | None


class CreateOrganizationRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    relationship: Relationship
    criticality: Criticality = "medium"
    opencti_organization_id: str | None = Field(default=None, max_length=100)


class UpdateOrganizationRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    relationship: Relationship | None = None
    criticality: Criticality | None = None
    opencti_organization_id: str | None = Field(default=None, max_length=100)
    #: Runs its OpenCTI events may start per day (UTC); the extra ones run the next day as one digest (M6).
    daily_run_cap: int | None = Field(default=None, ge=1, le=100)
    #: ``on`` watches in OpenCTI the reports and incidents that name it (#7464); 422 when it cannot be watched.
    monitoring: Literal["off", "on"] | None = None


class OrganizationContextResponse(BaseModel):
    organization_id: str
    #: Rises by one on every save; send it back with a save to be refused (409) if someone saved since.
    revision: int | None
    source: str | None
    updated_at: datetime | None
    profile: dict[str, Any]
    missing_fields: list[str]


class SaveContextRequest(BaseModel):
    profile: dict[str, Any]
    source: Literal["form", "api"] = "form"
    #: The revision the profile was edited from: another save since answers 409 (#5187); omitted, no check.
    revision: int | None = None


def organization_response(o: Organization) -> OrganizationResponse:
    return OrganizationResponse(
        id=str(o.id),
        name=o.name,
        role=o.role,
        relationship=o.relationship,
        criticality=o.criticality,
        opencti_organization_id=o.opencti_organization_id,
        monitoring=o.monitoring,
        daily_run_cap=o.daily_run_cap or 5,
        created_at=o.created_at,
        archived_at=o.archived_at,
    )


async def load_organization(db: AsyncSession, organization_id: uuid.UUID) -> Organization:
    found = await orgs.get_organization(db, organization_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    return found


async def _context(db: AsyncSession, organization: Organization) -> OrganizationContextResponse:
    row = await org_context.current_version(db, organization.id)
    profile = orgs.parse_for(organization, org_context.profile_json(row))
    return OrganizationContextResponse(
        organization_id=str(organization.id),
        revision=row.revision if row else None,
        source=row.source if row else None,
        updated_at=row.updated_at if row else None,
        profile=profile.model_dump(mode="json"),
        missing_fields=orgs.missing_for(organization, profile),
    )


@router.get("", response_model=list[OrganizationResponse])
async def list_organizations(
    include_archived: bool = False,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> list[OrganizationResponse]:
    """The primary organization first, then the tracked ones by name."""
    return [organization_response(o) for o in await orgs.list_organizations(db, include_archived=include_archived)]


@router.post("", response_model=OrganizationResponse, status_code=201)
async def create_organization(
    body: CreateOrganizationRequest,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> OrganizationResponse:
    """Add a tracked organization (administrators); monitoring starts off."""
    try:
        organization = await orgs.create_tracked(
            db,
            name=body.name,
            relationship=body.relationship,
            criticality=body.criticality,
            opencti_organization_id=body.opencti_organization_id,
        )
        await db.commit()
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await db.refresh(organization)
    return organization_response(organization)


@router.patch("/{organization_id}", response_model=OrganizationResponse)
async def update_organization(
    organization_id: uuid.UUID,
    body: UpdateOrganizationRequest,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> OrganizationResponse:
    """Edit an organization (administrators); the primary keeps its role and no relationship."""
    organization = await load_organization(db, organization_id)
    linked_before = organization.opencti_organization_id
    if body.name is not None:
        organization.name = body.name.strip()[:200]
    if body.relationship is not None:
        if organization.role == "primary":
            raise HTTPException(status_code=422, detail="the primary organization has no relationship")
        organization.relationship = body.relationship
    if body.criticality is not None:
        organization.criticality = body.criticality
    for link in MODULE_LINKS:
        if link in body.model_fields_set:
            setattr(organization, link, getattr(body, link) or None)
    if body.daily_run_cap is not None:
        if organization.role == "primary":
            raise HTTPException(status_code=422, detail="the daily run cap applies to tracked organizations")
        organization.daily_run_cap = body.daily_run_cap
    if body.monitoring is not None:
        if organization.role == "primary":
            raise HTTPException(status_code=422, detail="monitoring applies to tracked organizations")
        [result] = await org_monitoring.switch(db, [organization], body.monitoring)
        if result["refused"]:
            await db.rollback()
            raise HTTPException(status_code=422, detail=org_monitoring.refusal_text(result["refused"]))
    elif organization.opencti_organization_id != linked_before:
        await org_monitoring.after_link_change(db, organization)
    await db.commit()
    await db.refresh(organization)
    return organization_response(organization)


@router.post("/{organization_id}/archive", response_model=OrganizationResponse)
async def archive_organization(
    organization_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> OrganizationResponse:
    """Archive a tracked organization (administrators): kept with its profile, out of the list."""
    organization = await load_organization(db, organization_id)
    watched = organization.monitoring == "on"
    try:
        orgs.archive(organization)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if watched:
        await org_monitoring.reconcile(db)
    await db.commit()
    await db.refresh(organization)
    return organization_response(organization)


@router.get("/{organization_id}/context", response_model=OrganizationContextResponse)
async def get_organization_profile(
    organization_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> OrganizationContextResponse:
    """The current profile of one organization (empty, every field missing, before its first save)."""
    return await _context(db, await load_organization(db, organization_id))


@router.put("/{organization_id}/context", response_model=OrganizationContextResponse)
async def save_organization_profile(
    organization_id: uuid.UUID,
    body: SaveContextRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationContextResponse:
    """Save one organization's profile in place (administrators); 422 names the bad field, 409 a stale revision."""
    organization = await load_organization(db, organization_id)
    try:
        profile = orgs.parse_for(organization, body.profile)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        await org_context.save_version(
            db,
            profile,
            source=body.source,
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
    return await _context(db, organization)
