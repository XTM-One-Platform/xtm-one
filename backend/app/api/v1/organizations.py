# SPDX-License-Identifier: Apache-2.0

"""Organizations API (#9157, slice M1): the primary organization and the tracked ones.

``GET /api/v1/organizations`` lists them (every signed-in user, the primary
first); ``POST`` adds a tracked organization, ``PATCH /{id}`` edits it and
``POST /{id}/archive`` archives it (administrators). Each organization's
profile is ``GET`` / ``PUT /{id}/context`` with the sources of
``/api/v1/organization-context``, which stays and answers the primary.
Monitoring is never switched on here: a tracked organization starts ``off``
(``dev-docs/ctem-fleets.md`` section 9.7). The rules are
``services/organizations.py``'s.

Slice M3 (section 9.4): ``GET /opencti-identities?search=`` lists the
OpenCTI Organizations an administrator picks from (``GET
/opencti-identities/{identity_id}`` reads one, so a linked organization is
named in the Edit drawer, #9375 slice 3), ``POST
/{id}/opencti-identity`` links one (or creates it on ``create``), and
``POST /opencti-pirs`` plans the PIRs of the tracked organizations (a dry
run unless ``apply``), ``services/organization_opencti.py``'s rules.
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
from app.models.organization import Organization
from app.models.user import User
from app.services import organization_context as org_context
from app.services import organizations as orgs
from app.services.organization_opencti import Gql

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


class RunEstimateResponse(BaseModel):
    organization_id: str
    monitoring: str
    daily_run_cap: int
    window_days: int
    assignments: list[dict[str, Any]]
    expected_runs_per_month: int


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


class OpenCtiIdentity(BaseModel):
    id: str
    name: str
    aliases: list[str]
    organization_type: str | None


class LinkIdentityRequest(BaseModel):
    #: The OpenCTI Organization picked; empty with ``create`` to create one named like the organization.
    identity_id: str = Field(default="", max_length=100)
    create: bool = False


class LinkIdentityResponse(BaseModel):
    organization: OrganizationResponse
    organization_type_set: str | None


class PirSyncRequest(BaseModel):
    apply: bool = False
    #: ``pir_filters``: confidence at least this (0: no filter).
    min_confidence: int = Field(default=0, ge=0, le=100)


class PirSyncResponse(BaseModel):
    applied: bool
    report: dict[str, Any]



async def _opencti(db: AsyncSession, admin: User) -> Gql:
    from app.services.organization_opencti import opencti_gql

    gql = await opencti_gql(db, str(admin.id))
    if isinstance(gql, str):
        raise HTTPException(status_code=409, detail=gql)
    return gql


def _out(o: Organization) -> OrganizationResponse:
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


async def _load(db: AsyncSession, organization_id: uuid.UUID) -> Organization:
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
    return [_out(o) for o in await orgs.list_organizations(db, include_archived=include_archived)]


@router.get("/opencti-identities", response_model=list[OpenCtiIdentity])
async def search_opencti_identities(
    search: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> list[OpenCtiIdentity]:
    """OpenCTI Organizations matching *search* by name or alias, exact matches first (administrators)."""
    from app.services.organization_opencti import search_identities

    if not search.strip():
        raise HTTPException(status_code=422, detail="search is required")
    gql = await _opencti(db, admin)
    try:
        nodes = await search_identities(gql, search.strip()[:200])
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)[:300]) from None
    return [_identity_out(n) for n in nodes]


@router.get("/opencti-identities/{identity_id}", response_model=OpenCtiIdentity)
async def read_opencti_identity(
    identity_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OpenCtiIdentity:
    """One OpenCTI Organization by id, so a linked organization is named, never shown as its id (administrators)."""
    from app.services.organization_opencti import read_identity

    if not identity_id.strip() or len(identity_id) > 100:
        raise HTTPException(status_code=422, detail="identity_id must be 1 to 100 characters")
    gql = await _opencti(db, admin)
    try:
        node = await read_identity(gql, identity_id.strip())
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)[:300]) from None
    if not node or not node.get("id"):
        raise HTTPException(status_code=404, detail="OpenCTI holds no such Organization")
    return _identity_out(node)


def _identity_out(n: dict[str, Any]) -> OpenCtiIdentity:
    return OpenCtiIdentity(
        id=str(n["id"]),
        name=str(n.get("name") or ""),
        aliases=[str(a) for a in (n.get("x_opencti_aliases") or [])],
        organization_type=n.get("x_opencti_organization_type") or None,
    )


@router.post("/opencti-pirs", response_model=PirSyncResponse)
async def sync_opencti_pirs(
    body: PirSyncRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> PirSyncResponse:
    """Plan the PIRs of the tracked organizations (D2 = A); ``apply`` writes them and each profile's ``pir_ids``."""
    from app.services.organization_opencti import sync_pirs

    gql = await _opencti(db, admin)
    try:
        report = await sync_pirs(db, gql, user_id=admin.id, apply=body.apply, min_confidence=body.min_confidence)
        await db.commit()
    except RuntimeError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)[:300]) from None
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another save came in at the same time. Run the sync again."
        ) from None
    return PirSyncResponse(applied=body.apply, report=report.summary())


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
    return _out(organization)


@router.patch("/{organization_id}", response_model=OrganizationResponse)
async def update_organization(
    organization_id: uuid.UUID,
    body: UpdateOrganizationRequest,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> OrganizationResponse:
    """Edit an organization (administrators); the primary keeps its role and no relationship."""
    organization = await _load(db, organization_id)
    if body.name is not None:
        organization.name = body.name.strip()[:200]
    if body.relationship is not None:
        if organization.role == "primary":
            raise HTTPException(status_code=422, detail="the primary organization has no relationship")
        organization.relationship = body.relationship
    if body.criticality is not None:
        organization.criticality = body.criticality
    if "opencti_organization_id" in body.model_fields_set:
        organization.opencti_organization_id = body.opencti_organization_id or None
    if body.daily_run_cap is not None:
        if organization.role == "primary":
            raise HTTPException(status_code=422, detail="the daily run cap applies to tracked organizations")
        organization.daily_run_cap = body.daily_run_cap
    await db.commit()
    await db.refresh(organization)
    return _out(organization)


@router.get("/{organization_id}/run-estimate", response_model=RunEstimateResponse)
async def organization_run_estimate(
    organization_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> RunEstimateResponse:
    """Expected runs per month before monitoring is switched on (administrators, M6).

    One read-only OpenCTI count per enabled assignment whose trigger serves
    this organization, over the last 30 days, bounded by its daily cap. No
    model call, nothing saved (``dev-docs/ctem-fleets.md`` section 9.7).
    """
    from app.services.organization_run_cap import estimate_runs

    organization = await _load(db, organization_id)
    if organization.role != "tracked":
        raise HTTPException(status_code=422, detail="the run estimate applies to tracked organizations")
    gql = await _opencti(db, admin)
    return RunEstimateResponse(**await estimate_runs(db, gql, organization))


@router.post("/{organization_id}/opencti-identity", response_model=LinkIdentityResponse)
async def link_opencti_identity(
    organization_id: uuid.UUID,
    body: LinkIdentityRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> LinkIdentityResponse:
    """Link a tracked organization to its OpenCTI Organization (administrators).

    The type is set only when OpenCTI holds none; a new Organization is created only with ``create``.
    """
    from app.services.organization_opencti import link_identity

    organization = await _load(db, organization_id)
    if organization.role != "tracked":
        raise HTTPException(status_code=422, detail="only a tracked organization links to an OpenCTI identity")
    if not body.identity_id and not body.create:
        raise HTTPException(status_code=422, detail="pick an OpenCTI Organization, or confirm its creation")
    gql = await _opencti(db, admin)
    try:
        identity_id, type_set = await link_identity(
            gql,
            name=organization.name,
            relationship=organization.relationship or "",
            identity_id=body.identity_id.strip(),
            create=body.create,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)[:300]) from None
    organization.opencti_organization_id = identity_id
    await db.commit()
    await db.refresh(organization)
    return LinkIdentityResponse(organization=_out(organization), organization_type_set=type_set)


@router.post("/{organization_id}/archive", response_model=OrganizationResponse)
async def archive_organization(
    organization_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> OrganizationResponse:
    """Archive a tracked organization (administrators): kept with its profile, out of the list."""
    organization = await _load(db, organization_id)
    try:
        orgs.archive(organization)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await db.commit()
    await db.refresh(organization)
    return _out(organization)


@router.get("/{organization_id}/context", response_model=OrganizationContextResponse)
async def get_organization_profile(
    organization_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> OrganizationContextResponse:
    """The current profile of one organization (empty, every field missing, before its first save)."""
    return await _context(db, await _load(db, organization_id))


@router.put("/{organization_id}/context", response_model=OrganizationContextResponse)
async def save_organization_profile(
    organization_id: uuid.UUID,
    body: SaveContextRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationContextResponse:
    """Save one organization's profile in place (administrators); 422 names the bad field, 409 a stale revision."""
    organization = await _load(db, organization_id)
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
