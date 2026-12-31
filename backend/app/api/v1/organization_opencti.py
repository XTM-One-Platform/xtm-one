# SPDX-License-Identifier: Apache-2.0

"""The OpenCTI routes of the Organizations API (#9157), beside ``api/v1/organizations.py``.

Slice M3 (``dev-docs/ctem-fleets.md`` section 9.4): ``GET /opencti-identities?search=``
lists the OpenCTI Organizations an administrator picks from (``GET
/opencti-identities/{identity_id}`` reads one, so a linked organization is
named in the Edit drawer, #9375 slice 3), ``POST /{id}/opencti-identity``
links one (or creates it on ``create``), and ``POST /opencti-pirs`` plans the
PIRs of the tracked organizations (a dry run unless ``apply``),
``services/organization/opencti.py``'s rules. Slice M6 (section 9.7):
``GET /{id}/run-estimate`` counts in OpenCTI what monitoring would run.

Mounted before the generic router: ``/opencti-identities/{identity_id}`` is
read before ``/{organization_id}/context``.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.api.v1.organizations import OrganizationResponse, load_organization, organization_response
from app.core.database import get_db
from app.models.user import User
from app.services.organization.opencti import Gql

router = APIRouter()


class RunEstimateResponse(BaseModel):
    organization_id: str
    monitoring: str
    daily_run_cap: int
    window_days: int
    assignments: list[dict[str, Any]]
    expected_runs_per_month: int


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
    from app.services.organization.opencti import opencti_gql

    gql = await opencti_gql(db, str(admin.id))
    if isinstance(gql, str):
        raise HTTPException(status_code=409, detail=gql)
    return gql


@router.get("/opencti-identities", response_model=list[OpenCtiIdentity])
async def search_opencti_identities(
    search: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> list[OpenCtiIdentity]:
    """OpenCTI Organizations matching *search* by name or alias, exact matches first (administrators)."""
    from app.services.organization.opencti import search_identities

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
    from app.services.organization.opencti import read_identity

    if not identity_id.strip() or len(identity_id) > 100:
        raise HTTPException(status_code=422, detail="identity_id must be 1 to 100 characters")
    gql = await _opencti(db, admin)
    try:
        # #7464: the field names the organization or says OpenCTI is silent; it never waits longer than a person does.
        async with asyncio.timeout(10):
            node = await read_identity(gql, identity_id.strip())
    except TimeoutError:
        raise HTTPException(status_code=409, detail="OpenCTI did not answer") from None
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
    from app.services.organization.opencti import sync_pirs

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
    from app.services.organization.run_cap import estimate_runs

    organization = await load_organization(db, organization_id)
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
    from app.services.organization.opencti import link_identity

    organization = await load_organization(db, organization_id)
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
    from app.services.organization.monitoring import after_link_change

    organization.opencti_organization_id = identity_id
    await after_link_change(db, organization)
    await db.commit()
    await db.refresh(organization)
    return LinkIdentityResponse(organization=organization_response(organization), organization_type_set=type_set)
