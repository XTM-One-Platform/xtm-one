# SPDX-License-Identifier: Apache-2.0

"""The signals, exposure policy and cases settings API (#5251, slice 2).

Each domain of ``services/domain_settings.py`` is read and saved on its own path,
no longer as fields of the organization profile:

- ``GET`` / ``PUT /api/v1/signals/settings``;
- ``GET`` / ``PUT /api/v1/exposure-policy``;
- ``GET`` / ``PUT /api/v1/cases/settings``;
- the ticket behaviours of the cases (#5258): ``/api/v1/cases/ticket-behaviors``, one
  Default and one per team (``services/ctem/ticketing/ticket_behaviors.py``).

``GET`` (any signed-in user) answers the domain's fields, each field never saved
at its default, and the domain's ``revision``. ``PUT`` (administrators) sets the
fields it sends, every other field of the domain kept; 422 names an unknown
field or a bad value, 409 a ``revision`` another save replaced. While the readers
move off the profile (#5251), a save goes through the profile save, which writes
the domain's table too and runs the same checks as a profile save.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.api.v1 import organization_profile as profile_api
from app.core.database import get_db
from app.models.user import User
from app.services import domain_settings as ds
from app.services.organization import profile as org_context
from app.services.organizations import get_primary as get_primary_organization

signals_router = APIRouter()
exposure_policy_router = APIRouter()
cases_router = APIRouter()


class DomainSettingsResponse(BaseModel):
    #: ``signals``, ``exposure_policy`` or ``cases``.
    domain: str
    #: Rises by one on every save that changes the domain; send it back with a save (409 when stale).
    #: 0 before the first save.
    revision: int
    updated_at: datetime | None
    author_user_id: str | None
    #: Every field of the domain, a field never saved at its default.
    settings: dict[str, Any]
    #: #7389: on a save that changed the criticality settings, how many held signals are decided again
    #: (``{signals_to_check}``, ``None`` when not counted in time).
    criticality_recheck: dict[str, int | None] | None = None


class SaveDomainSettingsRequest(BaseModel):
    #: The fields of the domain to set; every other field kept as stored.
    settings: dict[str, Any]
    #: The revision the fields were edited from: another save since answers 409, nothing saved.
    revision: int | None = None


async def _answer(db: AsyncSession, domain: str) -> DomainSettingsResponse:
    primary = await get_primary_organization(db)
    row = await ds.settings_row(db, domain, primary.id) if primary is not None else None
    stored = dict(row.settings or {}) if row is not None else {}
    # The domain's fields with their defaults: the profile model validates them (one model, #5251 S2).
    settings = ds.domain_values(domain, org_context.parse_profile(stored).model_dump(mode="json"))
    return DomainSettingsResponse(
        domain=domain,
        revision=row.revision if row is not None else 0,
        updated_at=row.updated_at if row is not None else None,
        author_user_id=str(row.author_user_id) if row is not None and row.author_user_id else None,
        settings=settings,
    )


async def _save(db: AsyncSession, admin: User, domain: str, body: SaveDomainSettingsRequest) -> DomainSettingsResponse:
    unknown = sorted(set(body.settings) - set(ds.DOMAIN_FIELDS[domain]))
    if unknown:
        raise HTTPException(status_code=422, detail=f"not a field of the {domain} settings: {', '.join(unknown)}")
    if org_context.sends_accepted_risks(body.settings):
        raise HTTPException(status_code=409, detail=org_context.ACCEPTED_RISKS_MOVED)
    current_profile = await org_context.current_version(db)
    stored = org_context.parse_profile(org_context.profile_json(current_profile)).model_dump(mode="json")
    try:
        profile = org_context.parse_profile({**stored, **body.settings})
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    # Once the records own the asset rows the stored JSON carries none: the links are judged on the records.
    rows_from = (
        await org_context.hydrated_profile(db, current_profile)
        if await profile_api._rows_owned_by_records(db, current_profile)
        else None
    )
    profile = await profile_api._checked_profile(
        db, admin, stored if current_profile is not None else None, profile, links_against=rows_from
    )
    try:
        primary = await get_primary_organization(db)
        if primary is not None:
            # The domain row first, under its lock: a stale revision is refused before anything is written.
            # The profile save below then finds the same values there and leaves its revision as it is.
            await ds.save_settings(
                db,
                domain,
                primary.id,
                ds.domain_values(domain, profile.model_dump(mode="json")),
                author_user_id=admin.id,
                expected_revision=body.revision,
            )
        await org_context.save_version(
            db,
            profile,
            source="form",
            author_user_id=admin.id,
            audit_summary=f"{domain} settings saved: {', '.join(sorted(body.settings)) or 'no field'}",
        )
        await profile_api._audit_default_owner(db, admin, stored, profile)
        await db.commit()
    except ds.StaleSettingsError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"{exc}. Nothing was saved.") from None
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another save came in at the same time. Reload and save again."
        ) from None
    answer = await _answer(db, domain)
    if primary is not None and domain == "exposure_policy":
        answer.criticality_recheck = await profile_api.criticality_recheck(db, primary.id, stored, answer.settings)
    return answer


@signals_router.get("/settings", response_model=DomainSettingsResponse)
async def get_signals_settings(
    db: AsyncSession = Depends(get_db), _user: User = Depends(get_current_user)
) -> DomainSettingsResponse:
    """The signals settings: sources, outside lens, evidence health, owned domains, ranges, asset identity."""
    return await _answer(db, "signals")


@signals_router.put("/settings", response_model=DomainSettingsResponse)
async def save_signals_settings(
    body: SaveDomainSettingsRequest, db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)
) -> DomainSettingsResponse:
    """Set the signals settings *body* sends (administrators); 422 a bad field, 409 a stale ``revision``."""
    return await _save(db, admin, "signals", body)


@exposure_policy_router.get("", response_model=DomainSettingsResponse)
async def get_exposure_policy_settings(
    db: AsyncSession = Depends(get_db), _user: User = Depends(get_current_user)
) -> DomainSettingsResponse:
    """The exposure policy: prioritization policy, validation sample groups and controls, posture target."""
    return await _answer(db, "exposure_policy")


@exposure_policy_router.put("", response_model=DomainSettingsResponse)
async def save_exposure_policy_settings(
    body: SaveDomainSettingsRequest, db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)
) -> DomainSettingsResponse:
    """Set the exposure policy fields *body* sends (administrators); 422 a bad field, 409 a stale ``revision``."""
    return await _save(db, admin, "exposure_policy", body)


@cases_router.get("/settings", response_model=DomainSettingsResponse)
async def get_cases_settings(
    db: AsyncSession = Depends(get_db), _user: User = Depends(get_current_user)
) -> DomainSettingsResponse:
    """The cases settings: attention weights, recompute, default owner, decision fallback."""
    return await _answer(db, "cases")


@cases_router.put("/settings", response_model=DomainSettingsResponse)
async def save_cases_settings(
    body: SaveDomainSettingsRequest, db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)
) -> DomainSettingsResponse:
    """Set the cases settings *body* sends (administrators); 422 a bad field, 409 a stale ``revision``."""
    return await _save(db, admin, "cases", body)
