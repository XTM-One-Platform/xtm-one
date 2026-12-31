# SPDX-License-Identifier: Apache-2.0

"""Organization profile API (#8987): read for every signed-in user, save for administrators.

``GET /api/v1/organization`` answers the current profile, its
revision and the contract fields not filled; ``PUT`` and ``PATCH`` save it in
place (administrators only), refused with 409 when the ``revision`` sent is
not the stored one; each save is audited with the fields it changed
(#5187: the version history, the drafts, the chat proposals and the
first-login setup prompt were removed). ``GET /pirs`` lists the connected
OpenCTI's PIRs for the PIR picker (administrators). The rules are
``services/organization/profile.py``'s; agents read the same profile
through ``get_organization``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, File, Form, Header, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.core.database import get_db
from app.models.organization_profile import OrganizationProfileRecord
from app.models.user import User
from app.services.inventory.source_catalog import BY_KEY, SourceKey, sources_of
from app.services.organization import profile as org_context
from app.services.organizations import get_primary as get_primary_organization

router = APIRouter()


class OrganizationContextResponse(BaseModel):
    #: Rises by one on every save; send it back with a save to be refused (409) if someone saved since.
    revision: int | None
    #: Who wrote the last save: ``form``, ``api`` or ``import``.
    source: str | None
    #: When the last save was written.
    updated_at: datetime | None
    author_user_id: str | None
    profile: dict[str, Any]
    missing_fields: list[str]
    #: On a save: list field -> the names of the rows the profile held before and no longer holds (#1473).
    removed_rows: dict[str, list[str]] = {}
    #: Who set each field and why: field -> ``{source, basis}`` (#1773).
    sources: dict[str, Any] | None = None
    #: #4283: on a save that changed ``attack_surface.stale_after_days``, the dry run of the CTEM re-scope
    #: against the new threshold (stale_asset signals to withdraw, cases to close); nothing is written.
    stale_threshold_rescope: dict[str, Any] | None = Field(
        default=None,
        description="On a save that changed attack_surface.stale_after_days: the dry-run counts of the stale_asset re-scope.",
    )
    #: #7389: on a save that changed the criticality settings of the policy, ``{signals_to_check}``: how many held
    #: signals are decided again (``None``: not counted in time).
    criticality_recheck: dict[str, int | None] | None = Field(
        default=None,
        description="On a save that changed the criticality settings of the policy: the held signals decided again.",
    )


class SaveOrganizationContextRequest(BaseModel):
    profile: dict[str, Any]
    source: Literal["form", "api"] = "form"
    #: The revision the profile was edited from: another save since answers 409, nothing saved (#5187).
    #: Omitted: no check (a script that read nothing).
    revision: int | None = None
    #: The primary assets this save renames, new name -> previous name (#6629): their links follow.
    #: ``{}`` says none was renamed. Omitted: a rename is recognised only when one name is gone, one
    #: is new and nothing else differs. Never stored.
    renamed_primary_assets: dict[str, str] | None = Field(default=None, max_length=200)


class PatchOrganizationContextRequest(BaseModel):
    #: Top-level profile fields to set (#1738), every other field kept as stored. The asset rows
    #: (``assets_exposure``, ``asset_groups``) are never sent: the row API owns them.
    fields: dict[str, Any]
    #: The revision the fields were edited from: another save since answers 409, nothing saved.
    revision: int | None = None
    #: As on the whole save: the primary assets renamed, new name -> previous name (#6629).
    renamed_primary_assets: dict[str, str] | None = Field(default=None, max_length=200)


class OpenCrqSyncRequest(BaseModel):
    #: False (default) answers the plan and writes nothing.
    apply: bool = False
    tenant_id: str = ""
    #: The lowest OpenCRQ criticality the check pulls (low, medium, high, very_high, #1558);
    #: empty: the saved primary-asset sync's filter, else high.
    min_criticality: Literal["", "low", "medium", "high", "very_high"] = ""


class OpenCrqSyncResponse(BaseModel):
    applied: bool
    plan: dict[str, Any]
    errors: list[str]
    version: int | None


class OrganizationPir(BaseModel):
    id: str
    name: str


class OrganizationPirsResponse(BaseModel):
    pirs: list[OrganizationPir]
    #: ``None`` when read; otherwise why there is none (the page shows the saved names). ``community_edition``:
    #: that OpenCTI has no PIRs until it is upgraded, nothing failed.
    unavailable: Literal["not_connected", "unreadable", "community_edition"] | None = None
    #: The connected OpenCTI's base URL, to link each PIR; empty when not connected.
    opencti_url: str = ""


def _response(
    row: OrganizationProfileRecord | None,
    removed_rows: dict[str, list[str]] | None = None,
    *,
    profile: org_context.OrganizationProfile | None = None,
) -> OrganizationContextResponse:
    profile = profile if profile is not None else org_context.parse_profile(org_context.profile_json(row))
    # #1752 slice 3b: the profile API carries profile fields only. The asset and group rows are the
    # Inventory's (/api/v1/inventory/assets, /api/v1/inventory/asset-groups; #5251 S4a: no count here).
    return OrganizationContextResponse(
        revision=row.revision if row else None,
        source=row.source if row else None,
        updated_at=row.updated_at if row else None,
        author_user_id=str(row.author_user_id) if row and row.author_user_id else None,
        profile=profile.model_dump(mode="json", exclude=set(org_context.RECORD_LIST_FIELDS)),
        missing_fields=org_context.missing_fields(profile),
        removed_rows=removed_rows or {},
        sources=row.sources if row else None,
    )


async def _write_answer(
    db: AsyncSession,
    row: OrganizationProfileRecord,
    removed_rows: dict[str, list[str]],
) -> OrganizationContextResponse:
    """The answer of a PUT: the rows read from the records, as GET and PATCH answer them (#1752)."""
    profile = await org_context.hydrated_profile(db, row) if getattr(row, "organization_id", None) else None
    return _response(row, removed_rows, profile=profile)


async def criticality_recheck(
    db: AsyncSession, organization_id: uuid.UUID | None, before: dict[str, Any] | None, after: dict[str, Any]
) -> dict[str, int | None] | None:
    """#7389: the held signals a save decides again, ``None`` when it left the criticality settings as they were."""
    from app.services.ctem.scoping.changed_recheck import count_held

    was, now = ((p or {}).get("prioritization_policy") for p in (before, after))
    if organization_id is None or org_context.criticality_settings(was) == org_context.criticality_settings(now):
        return None
    return {"signals_to_check": await count_held(db, organization_id)}


async def _with_rechecks(
    db: AsyncSession,
    answer: OrganizationContextResponse,
    row: OrganizationProfileRecord,
    before: dict[str, Any] | None,
) -> OrganizationContextResponse:
    """*answer* with what the save sets off: the signals decided again (#7389), the re-scope dry run a
    ``stale_after_days`` change calls for (#4283 point 3)."""
    from app.core.config import settings
    from app.services.ctem.cases import stale_signal_rescope as caseless

    saved = org_context.profile_json(row)
    answer.criticality_recheck = await criticality_recheck(db, getattr(row, "organization_id", None), before, saved)
    change = caseless.threshold_changed(before, saved)
    organization_id = getattr(row, "organization_id", None)
    ages = "asset_retention"
    if organization_id is not None and (change is not None or (before or {}).get(ages) != saved.get(ages)):
        # #7459: the two ages apply at the next evaluation: it runs now instead of within a day.
        from app.services.ctem.cases.inventory_staleness import release_pass_slot

        await release_pass_slot()
    if change is None or organization_id is None or settings.is_copilot_like:
        return answer
    answer.stale_threshold_rescope = await caseless.threshold_preview(organization_id, change)
    return answer


def _stale_base(revision: int | None, current: OrganizationProfileRecord | None) -> None:
    """409 when *revision* is given and another save came in since it was read (#1473; #5187)."""
    try:
        org_context.check_revision(revision, current)
    except org_context.StaleRevisionError as exc:
        raise HTTPException(status_code=409, detail=f"{exc} Nothing was saved.") from None


@router.get("", response_model=OrganizationContextResponse)
async def get_organization_context(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> OrganizationContextResponse:
    """The current profile (empty with every field missing before the first save).

    Profile fields only (#1752): no asset or group row, whatever the inventory
    size. The rows are read and written through the Inventory API, never through
    the profile.
    """
    row, profile = await org_context.current_profile(db)
    # #5043: the name field shows the primary organization's name (created at startup) until one is saved.
    if not profile.name.strip():
        primary = await get_primary_organization(db)
        if primary is not None and primary.name.strip():
            profile = profile.model_copy(update={"name": primary.name})
    return _response(row, profile=profile)


class OrganizationContextInjection(BaseModel):
    #: Whether every agent's system prompt starts with the organization summary
    #: (#11533); an agent or an assignment may override it (inherit | always | off).
    enabled: bool


async def _injection(db: AsyncSession) -> OrganizationContextInjection:
    from app.services.organization.injection import platform_enabled

    return OrganizationContextInjection(enabled=await platform_enabled(db))


@router.get("/injection", response_model=OrganizationContextInjection)
async def get_organization_context_injection(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> OrganizationContextInjection:
    """The platform default of the cascade assignment > agent > platform."""
    return await _injection(db)


@router.put("/injection", response_model=OrganizationContextInjection)
async def save_organization_context_injection(
    body: OrganizationContextInjection,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationContextInjection:
    """Turn the organization summary on or off for every agent that inherits (administrators, audited)."""
    from app.api.v1.platform_settings_helpers import get_platform_settings
    from app.services.audit import log_audit

    # A former client's ``categories`` is ignored (#5929): the selection is gone.
    settings_row = await get_platform_settings(db)
    if bool(settings_row.organization_context_enabled) != body.enabled:
        settings_row.organization_context_enabled = body.enabled
        await log_audit(
            db,
            user=admin,
            action="configure",
            entity_type="organization_context",
            entity_name="injection",
            summary=f"Organization summary in every agent: {'on' if body.enabled else 'off'}",
            details={"enabled": body.enabled},
        )
    await db.commit()
    return await _injection(db)


class AttackSurfaceProviders(BaseModel):
    #: The integration providers the attack surface pass reads (CTEM-26), in order.
    providers: list[str]


@router.get("/attack-surface/providers", response_model=AttackSurfaceProviders)
async def list_attack_surface_providers(
    _user: User = Depends(get_current_user),
) -> AttackSurfaceProviders:
    """The providers the outside lens can read, so the Settings picker grows with each new reader."""
    from app.services.ctem.scoping.surface_source import SUPPORTED_PROVIDERS

    return AttackSurfaceProviders(providers=list(SUPPORTED_PROVIDERS))


async def _checked_profile(
    db: AsyncSession,
    admin: User,
    stored: dict[str, Any] | None,
    profile: org_context.OrganizationProfile,
    *,
    links_against: org_context.OrganizationProfile | None = None,
) -> org_context.OrganizationProfile:
    """The checks every hand save runs (form PUT, #1473): 422 on the first problem.

    Links between lists (``check_links``) and the #1367 lock on synced rows; then each
    PIR is stored with its OpenCTI name (#11589). The ticket behaviours (#5258) are no
    profile field: ``/api/v1/cases/ticket-behaviors`` checks each on its own save.
    *links_against* (#1752) is the profile whose asset rows the links are judged
    on: the records' rows once the profile API no longer writes them.
    """
    from app.services.inventory.assets_import import check_links
    from app.services.inventory.locks import synced_edit_problems
    from app.services.organization.opencti_pirs import name_saved_pirs

    problems = check_links(profile if links_against is None else _with_rows(profile, links_against))
    if problems:
        raise HTTPException(status_code=422, detail=problems[0])
    # A synced row is read-only by hand on every surface: only its local fields change (#1367).
    locked = synced_edit_problems(stored, profile.model_dump(mode="json"))
    if locked:
        raise HTTPException(status_code=422, detail=locked[0])
    run_as_problem = await _evidence_health_run_as_problem(db, profile, stored)
    if run_as_problem:
        raise HTTPException(status_code=422, detail=run_as_problem)
    retention_problem = org_context.retention_problem(stored, profile)
    if retention_problem:
        raise HTTPException(status_code=422, detail=retention_problem)
    return await name_saved_pirs(db, user_id=admin.id, profile=profile)


async def _evidence_health_run_as_problem(
    db: AsyncSession, profile: org_context.OrganizationProfile, stored: dict[str, Any] | None
) -> str | None:
    """Why ``evidence_health.run_as_user_id`` cannot read the pass's integration, or ``None`` (#2739).

    Judged on the integration the pass reads (the declared one, else the single
    connected one, ``resolve_pass``); with none to read yet, only the user is checked.
    Only when the run-as or the integration changes: a save of another section never
    fails on a run-as that lost its connection since (the pass shows that error).
    """
    from app.services import module_run_as
    from app.services.ctem.signals import evidence_pass

    settings = profile.evidence_health
    run_as = (settings.run_as_user_id or "").strip()
    if not run_as:
        return None
    before = (stored or {}).get("evidence_health") or {}
    if (
        isinstance(before, dict)
        and (before.get("run_as_user_id") or "").strip() == run_as
        and (before.get("integration") or "").strip() == (settings.integration or "").strip()
    ):
        return None
    integration = (settings.integration or "").strip()
    if not integration:
        _state, integration = evidence_pass.resolve_pass(
            settings.model_copy(update={"enabled": None}), await evidence_pass.connected_integration_ids(db)
        )
    if integration:
        refusal = await module_run_as.integration_refusal(db, run_as, integration)
    else:
        from app.models.user import User

        try:
            user = await db.get(User, uuid.UUID(run_as))
        except ValueError:
            user = None
        refusal = None if user is not None and user.is_active else "the run-as user is deactivated or no longer exists"
    return f"evidence_health.run_as_user_id: {refusal}" if refusal else None


async def _lock_base(db: AsyncSession, current: OrganizationProfileRecord | None) -> dict[str, Any] | None:
    """The profile a hand save is judged against: the one ``GET`` answered (#1738), ``None`` before the first save.

    Once the asset records are imported (#1543) the asset and group rows come
    from the records, where a sync writes its fresh values (``last_seen``):
    judging the submitted rows against the stored version JSON refused a save
    that never touched them.
    """
    if current is None:
        return None
    if getattr(current, "organization_id", None) is None:
        return org_context.parse_profile(org_context.profile_json(current)).model_dump(mode="json")
    return (await org_context.hydrated_profile(db, current)).model_dump(mode="json")


#: The fields a ``PATCH`` never sets and a ``PUT`` ignores once the records own the rows (#1543, #1752).
_ROW_FIELDS: frozenset[str] = org_context.RECORD_LIST_FIELDS


def _with_rows(
    profile: org_context.OrganizationProfile, rows_from: org_context.OrganizationProfile
) -> org_context.OrganizationProfile:
    """*profile* with the asset and group rows of *rows_from*."""
    return profile.model_copy(
        update={"assets_exposure": rows_from.assets_exposure, "asset_groups": rows_from.asset_groups}
    )


async def _rows_owned_by_records(db: AsyncSession, current: OrganizationProfileRecord | None) -> bool:
    """Whether the asset records own the rows (#1543): then a profile save never writes them (#1752)."""
    from app.services.inventory import asset_records as records

    organization_id = getattr(current, "organization_id", None) if current is not None else None
    return organization_id is not None and await records.is_imported(db, organization_id)


def _stored_rows(submitted: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
    """*submitted* with the row fields of *stored* in place of its own (a client's row lists are ignored).

    The stored version's lists go back unchanged, so ``save_version`` sees no
    list change and never rewrites a record: a sync running during the save
    cannot turn it into a conflict or a lock refusal (#1752).
    """
    kept = {k: v for k, v in submitted.items() if k not in _ROW_FIELDS}
    for name in _ROW_FIELDS:
        if name in stored:
            kept[name] = stored[name]
    return kept


async def _audit_default_owner(db: AsyncSession, admin: User, before: Any, profile: Any) -> None:
    """One audit entry when the default case owner changes (#4963); the caller commits.

    The owner fingerprint of the case routing includes it, so the next sweep routes the open
    fallback cases again (never a case a person assigned).
    """
    from app.services.audit import log_audit

    # #5151: the Decision fallback of the Response tab is audited the same way.
    for field, name in (("case_default_owner", "Default case owner"), ("case_decision_fallback", "Decision fallback")):
        old = str((before or {}).get(field) or "").strip()
        new = str(getattr(profile, field, "") or "").strip()
        if old == new:
            continue
        await log_audit(
            db,
            user=admin,
            action="update",
            entity_type="ctem_settings",
            entity_name=name,
            summary=f"{name}: {old or '(none)'} -> {new or '(none)'}",
            details={"field": field, "old": old, "new": new},
        )


@router.patch("", response_model=OrganizationContextResponse)
async def patch_organization_context(
    body: PatchOrganizationContextRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationContextResponse:
    """Save *body.fields*, every other field as stored (administrators, #1738).

    A settings card that edits the owned domains, the outside lens or the
    policy sends its fields alone: no asset row travels, so a synced row a
    sync moved since the last save never blocks it. 422 names an unknown
    field, a row field or a bad value; 409 a stale ``revision``.
    """
    known = set(org_context.OrganizationProfile.model_fields)
    rows = sorted(_ROW_FIELDS & set(body.fields))
    if rows:
        raise HTTPException(
            status_code=422,
            detail=f"{', '.join(rows)}: change the asset rows from the Inventory, not with a profile patch",
        )
    unknown = sorted(set(body.fields) - known)
    if unknown:
        raise HTTPException(status_code=422, detail=f"not a field of the organization profile: {', '.join(unknown)}")
    current = await org_context.current_version(db)
    _stale_base(body.revision, current)
    stored = org_context.parse_profile(org_context.profile_json(current)).model_dump(mode="json")
    try:
        profile = org_context.parse_profile({**stored, **body.fields})
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    # The asset lists are the stored ones, unchanged: the lock judges the patched sections only.
    # Once the records own the rows the stored JSON carries none: the links are judged on the records (#5251).
    rows_from = await org_context.hydrated_profile(db, current) if await _rows_owned_by_records(db, current) else None
    profile = await _checked_profile(
        db, admin, stored if current is not None else None, profile, links_against=rows_from
    )
    try:
        row = await org_context.save_version(
            db,
            profile,
            source="form",
            author_user_id=admin.id,
            expected_revision=body.revision,
            renamed_primary_assets=body.renamed_primary_assets,
        )
        await _audit_default_owner(db, admin, stored, profile)
        await db.commit()
    except org_context.StaleRevisionError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"{exc} Nothing was saved.") from None
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another save came in at the same time. Reload and save again."
        ) from None
    await db.refresh(row)
    answer = _response(
        row,
        org_context.removed_rows(stored, profile.model_dump(mode="json")),
        profile=await org_context.hydrated_profile(db, row) if getattr(row, "organization_id", None) else None,
    )
    return await _with_rechecks(db, answer, row, stored if current is not None else None)


@router.put("", response_model=OrganizationContextResponse)
async def save_organization_context(
    body: SaveOrganizationContextRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationContextResponse:
    """Save *body.profile* in place (administrators); 422 names the bad field, 409 a stale ``revision``."""
    submitted = dict(body.profile or {})
    if org_context.sends_accepted_risks(submitted):
        raise HTTPException(status_code=409, detail=org_context.ACCEPTED_RISKS_MOVED)
    # #1383: the reference exchange rates are set by API or by an agent, not by the
    # settings form; #1432: the form sends the shipped products (an empty list clears
    # them), and a client that leaves the key out keeps the stored ones.
    # A save that does not send one keeps the stored value.
    # #1773: the PIR details are set by API or an agent too; a form save that leaves them out keeps them.
    kept = [key for key in ("fx_rates", "shipped_products", "pir_details") if key not in submitted]
    # #4305: the reachability controls too (set by API or an agent; the form does not send them yet).
    if "validation_reachability_controls" not in submitted:
        kept.append("validation_reachability_controls")
    # #4963: the default case owner is set from the CTEM settings; a profile form save that leaves it out keeps it.
    if "case_default_owner" not in submitted:
        kept.append("case_default_owner")
    # #5151: the Decision fallback too (set from the Response tab card alone).
    if "case_decision_fallback" not in submitted:
        kept.append("case_decision_fallback")
    # #7459: the removal of unseen assets too (set from the Inventory configuration card alone).
    if "asset_retention" not in submitted:
        kept.append("asset_retention")
    if kept:
        current = await org_context.current_version(db)
        stored_json = org_context.profile_json(current)
        for key in kept:
            if stored_json.get(key):
                submitted[key] = stored_json[key]
    current = await org_context.current_version(db)
    _stale_base(body.revision, current)
    rows_from: org_context.OrganizationProfile | None = None
    stored: dict[str, Any] | None
    if await _rows_owned_by_records(db, current):
        # #1752: the rows are the row API's alone. The request's row lists are ignored and the stored
        # ones kept, so the save never rewrites a record and a sync running meanwhile never refuses it.
        stored = org_context.parse_profile(org_context.profile_json(current)).model_dump(mode="json")
        submitted = _stored_rows(submitted, stored)
        rows_from = await org_context.hydrated_profile(db, current)
    else:
        stored = await _lock_base(db, current)
        # #1752 slice 3b: GET answers no asset or group row, so a save that leaves a row list out keeps the stored one.
        for name in sorted(_ROW_FIELDS):
            if name not in submitted and stored is not None and stored.get(name):
                submitted[name] = stored[name]
    try:
        profile = org_context.parse_profile(submitted)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    profile = await _checked_profile(db, admin, stored, profile, links_against=rows_from)
    # Read before the save: the save writes the same session row in place.
    before = dict(org_context.profile_json(current)) if current is not None else None
    try:
        row = await org_context.save_version(
            db,
            profile,
            source=body.source,
            author_user_id=admin.id,
            expected_revision=body.revision,
            renamed_primary_assets=body.renamed_primary_assets,
        )
        await _audit_default_owner(db, admin, before, profile)
        await db.commit()
    except org_context.StaleRevisionError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"{exc} Nothing was saved.") from None
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another save came in at the same time. Reload and save again."
        ) from None
    await db.refresh(row)
    answer = await _write_answer(db, row, org_context.removed_rows(stored, profile.model_dump(mode="json")))
    return await _with_rechecks(db, answer, row, before)


class EnterpriseKnowledgeLink(BaseModel):
    knowledge_base_id: str
    label: str
    kind: str
    #: Whether the caller can read (and so an agent acting for them can search) it.
    readable: bool


@router.get("/enterprise-knowledge", response_model=list[EnterpriseKnowledgeLink])
async def list_enterprise_knowledge(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[EnterpriseKnowledgeLink]:
    """The knowledge bases the profile links as enterprise knowledge (#11543), each readable or not for the caller.

    A knowledge base the caller cannot read is named by the label saved with
    the link, never by its own name.
    """
    from app.services.organization.enterprise_knowledge import linked_knowledge_bases

    row = await org_context.current_version(db)
    profile = org_context.parse_profile(org_context.profile_json(row))
    links = await linked_knowledge_bases(db, profile, user_id=user.id, is_admin=bool(user.is_admin))
    return [EnterpriseKnowledgeLink(**vars(link)) for link in links]


class AssetImportRowError(BaseModel):
    line: int
    name: str
    message: str


class AssetsImportResponse(BaseModel):
    #: False: a preview, nothing saved. True: the rows were saved as ``version``.
    applied: bool
    #: The rows the file holds, parsed (``source`` is ``csv``).
    assets: list[dict[str, Any]]
    #: The asset groups the file declares (rows typed ``asset_group``, #11781).
    groups: list[dict[str, Any]] = []
    #: primary asset name -> asset names the file links to it.
    links: dict[str, list[str]]
    errors: list[AssetImportRowError]
    unknown_primary_assets: list[str]
    #: Asset names already in the profile that the file replaces.
    replaced: list[str]
    version: int | None = None


@router.post("/assets/import", response_model=AssetsImportResponse)
async def import_organization_assets(
    file: UploadFile = File(...),
    apply: bool = Form(default=False),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AssetsImportResponse:
    """Assets and exposure from a CSV (administrators, #11543): a preview, then ``apply=true`` saves.

    The preview lists every row parsed or refused with its line and reason;
    ``apply=true`` with a row refused is 422 (fix the file, preview again).
    Rows are upserted by name, rows the file does not name are kept, and the
    primary asset links the file names are added. 422 names a bad file.
    """
    from app.services.inventory import assets_import

    content = await file.read(assets_import.MAX_BYTES + 1)
    # Planned on the records' lists (#1543): the stored JSON misses the row writes, and its save would remove them.
    _row, profile = await org_context.current_profile(db)
    try:
        preview = assets_import.parse_assets_csv(content, profile)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    response = AssetsImportResponse(
        applied=False,
        assets=[asset.model_dump(mode="json") for asset in preview.assets],
        groups=[group.model_dump(mode="json") for group in preview.groups],
        links=preview.links,
        errors=[AssetImportRowError(line=e.line, name=e.name, message=e.message) for e in preview.errors],
        unknown_primary_assets=preview.unknown_primary_assets,
        replaced=preview.replaced,
    )
    if not apply:
        return response
    if preview.errors:
        raise HTTPException(
            status_code=422, detail=f"{len(preview.errors)} row(s) refused; fix the file and preview again."
        )
    try:
        merged = assets_import.merge_assets(profile, preview)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        saved = await org_context.save_version(db, merged, source="api", author_user_id=admin.id)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another save came in at the same time. Reload and import again."
        ) from None
    response.applied = True
    response.version = saved.version
    return response


class CanonicalAssetsPage(BaseModel):
    #: One summary per canonical asset (one real thing across sources, #1178).
    items: list[dict[str, Any]]
    total: int
    offset: int
    limit: int


async def _built_store(db: AsyncSession) -> uuid.UUID | None:
    """The primary's store built from its current profile, committed when the read had to build it."""
    from app.services.inventory.asset_store import ensure_built

    org = await ensure_built(db)
    await db.commit()
    return org


@router.get("/assets", response_model=CanonicalAssetsPage)
async def list_canonical_assets(
    q: str = Query("", max_length=200),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    category: list[str] = Query(default_factory=list, max_length=50),
    subcategory: list[str] = Query(default_factory=list, max_length=50),
    criticality: list[str] = Query(default_factory=list, max_length=50),
    internet_facing: list[str] = Query(default_factory=list, max_length=50),
    asset_owner: list[str] = Query(default_factory=list, max_length=50),
    device_user: list[str] = Query(default_factory=list, max_length=50),
    source: list[str] = Query(default_factory=list, max_length=50),
    group: list[str] = Query(default_factory=list, max_length=50),
    stale: list[str] = Query(default_factory=list, max_length=2),
    sort: Literal["name", "first_seen", "last_seen"] = Query("name"),
    order: Literal["asc", "desc"] = Query("asc"),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> CanonicalAssetsPage:
    """The canonical assets (one per real thing, its sources and software count), a page in the order asked.

    ``sort`` is ``name`` (the default), ``first_seen`` or ``last_seen`` (#7460: the earliest and the latest date
    the asset's sources give); an asset without the date comes last in both orders.

    Each says whether it is ``stale``: no source has seen it for ``attack_surface.stale_after_days`` (#7459).

    Each filter (repeated for several values) keeps the assets holding one of its values; ``group``
    takes asset group ids and keeps the assets one of whose records is a member (#1556).
    """
    from app.services.ctem.assets.live_devices import stale_since
    from app.services.inventory.asset_store import list_assets

    org = await _built_store(db)
    if org is None:
        return CanonicalAssetsPage(items=[], total=0, offset=offset, limit=limit)
    filters = {
        "category": category,
        "subcategory": subcategory,
        "criticality": criticality,
        "internet_facing": internet_facing,
        "asset_owner": asset_owner,
        "device_user": device_user,
        "source": source,
        "group": group,
        "stale": stale,
    }
    page = await list_assets(
        db,
        org,
        q=q,
        offset=offset,
        limit=limit,
        filters=filters,
        sort=sort,
        descending=order == "desc",
        stale_since=await stale_since(db, org),
    )
    return CanonicalAssetsPage(**vars(page))


@router.get("/assets/facets")
async def read_asset_facets(
    q: str = Query("", max_length=200),
    category: list[str] = Query(default_factory=list, max_length=50),
    subcategory: list[str] = Query(default_factory=list, max_length=50),
    criticality: list[str] = Query(default_factory=list, max_length=50),
    internet_facing: list[str] = Query(default_factory=list, max_length=50),
    asset_owner: list[str] = Query(default_factory=list, max_length=50),
    device_user: list[str] = Query(default_factory=list, max_length=50),
    source: list[str] = Query(default_factory=list, max_length=50),
    group: list[str] = Query(default_factory=list, max_length=50),
    stale: list[str] = Query(default_factory=list, max_length=2),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, list[dict[str, Any]]]:
    """Each value the asset list filters on with its asset count, given the search and the other filters picked."""
    from app.services.ctem.assets.live_devices import stale_since
    from app.services.inventory.asset_store import FILTER_FIELDS, asset_facets

    org = await _built_store(db)
    if org is None:
        return {name: [] for name in (*FILTER_FIELDS, "stale", "source", "group")}
    filters = {
        "category": category,
        "subcategory": subcategory,
        "criticality": criticality,
        "internet_facing": internet_facing,
        "asset_owner": asset_owner,
        "device_user": device_user,
        "source": source,
        "group": group,
        "stale": stale,
    }
    return await asset_facets(db, org, q=q, filters=filters, stale_since=await stale_since(db, org))


class AssetRetentionPreview(BaseModel):
    """What two ages would do to the inventory as it stands (#7459)."""

    #: The assets no source has seen for ``stale_after_days``.
    stale: int = 0
    #: Those a run would remove, and why the others unseen for as long stay (reason -> assets).
    to_remove: int = 0
    kept: dict[str, int] = Field(default_factory=dict)
    #: ``False``: the count was stopped, ``to_remove`` is a lower bound.
    complete: bool = True
    #: The last whole run: when, the age it used and the assets it removed.
    last_run: dict[str, Any] | None = None


@router.get("/assets/retention", response_model=AssetRetentionPreview)
async def preview_asset_retention(
    stale_after_days: int = Query(..., ge=1, le=365),
    remove_after_days: int = Query(..., ge=2, le=3650),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> AssetRetentionPreview:
    """The stale assets and the ones the next run would remove with these two ages; nothing is written."""
    from app.services.ctem.assets import asset_removal

    org = await _built_store(db)
    if org is None:
        return AssetRetentionPreview()
    counts = await asset_removal.preview(
        db, org, stale_after_days=stale_after_days, remove_after_days=remove_after_days
    )
    return AssetRetentionPreview(**counts, last_run=await asset_removal.last_run())


@router.get("/assets/identity")
async def read_asset_identity(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """How assets are matched and which source each field shows: the saved settings, the defaults, the effective.

    Saved with the profile (``asset_identity``, administrators, ``PUT /organization``).
    """
    from app.services.domain_settings import stored_profile
    from app.services.inventory import asset_identity as identity
    from app.services.inventory.asset_store import identity_settings
    from app.services.organization.profile import current_version

    version = await current_version(db, None)
    key_order, precedence = identity_settings(await stored_profile(db, version))
    return {
        "saved": {"key_order": list(key_order), "precedence": {k: list(v) for k, v in precedence.items()}},
        "defaults": {
            "key_order": list(identity.DEFAULT_KEY_ORDER),
            "weak_keys": sorted(identity.WEAK_KINDS),
            "precedence": {k: list(v) for k, v in identity.DEFAULT_PRECEDENCE.items()},
            "fallback_precedence": list(identity.FALLBACK_PRECEDENCE),
            "local_fields": sorted(identity.DEFAULT_LOCAL_FIELDS),
        },
        "effective": {
            "key_order": list(key_order or identity.DEFAULT_KEY_ORDER),
            "precedence": {k: list(v) for k, v in {**identity.DEFAULT_PRECEDENCE, **precedence}.items()},
        },
    }


class AssetLookupRequest(BaseModel):
    #: The identifiers a platform holds for its own objects: hostnames, FQDNs, IP or MAC addresses.
    keys: list[str] = Field(min_length=1, max_length=200)


class AssetLookupMatch(BaseModel):
    key: str
    id: str
    name: str
    category: Any = None
    criticality: Any = None
    internet_facing: Any = None
    owner: Any = None
    #: How many assets the answering reading holds (a shared IP): the first by name answers.
    matches: int
    #: The reading that answered, strongest first (#2803): reference, fqdn, name, hostname, ip, mac.
    match_kind: str = ""
    #: Several assets hold the answering reading.
    ambiguous: bool = False
    #: The asset's page in the CTEM inventory.
    url: str


class AssetLookupResponse(BaseModel):
    items: list[AssetLookupMatch]


@router.post("/assets/lookup", response_model=AssetLookupResponse)
async def lookup_canonical_assets(
    body: AssetLookupRequest,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> AssetLookupResponse:
    """The inventory assets the given identifiers name, for a platform's cross-product pivot.

    OpenCTI, OpenAEV and OpenCRQ call it with the user's own token (the user
    reads what the inventory list answers him); a key no asset holds is absent.
    """
    from app.services.email import platform_url
    from app.services.inventory.asset_store import find_assets_by_identifier

    org = await _built_store(db)
    if org is None:
        return AssetLookupResponse(items=[])
    found = await find_assets_by_identifier(db, org, body.keys)
    base = platform_url()
    return AssetLookupResponse(
        items=[
            AssetLookupMatch(key=key, url=f"{base}/ctem/inventory/assets/{match['id']}", **match)
            for key, match in found.items()
        ]
    )


@router.get("/assets/by-software", response_model=CanonicalAssetsPage)
async def list_assets_of_software(
    product: str = Query(..., min_length=1, max_length=200),
    vendor: str = Query("", max_length=200),
    version: str = Query("", max_length=100),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> CanonicalAssetsPage:
    """The assets running a software (vendor and version optional), with the version each runs."""
    from app.services.inventory.asset_store import assets_of_software

    org = await _built_store(db)
    if org is None:
        return CanonicalAssetsPage(items=[], total=0, offset=offset, limit=limit)
    page = await assets_of_software(
        db, org, product=product, vendor=vendor, version=version, offset=offset, limit=limit
    )
    return CanonicalAssetsPage(**vars(page))


@router.get("/software", response_model=CanonicalAssetsPage)
async def list_organization_software(
    q: str = Query("", max_length=200),
    # Several values of one filter answer any of them (the Software tab's multi-select filters, #1495 slice 2).
    type: list[str] = Query(default_factory=list, max_length=10),
    vendor: str = Query("", max_length=200),
    source: list[str] = Query(default_factory=list, max_length=50),
    origin: list[str] = Query(default_factory=list, max_length=10),
    cpe_state: list[str] = Query(default_factory=list, max_length=10),
    unknown_version: bool | None = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> CanonicalAssetsPage:
    """The organization's software (#1495): per software its type, CPE and its state, version and asset counts."""
    from app.services.inventory.software_store import list_software

    org = await _built_store(db)
    if org is None:
        return CanonicalAssetsPage(items=[], total=0, offset=offset, limit=limit)
    page = await list_software(
        db,
        org,
        q=q,
        software_type=type,
        vendor=vendor,
        source=source,
        origin=origin,
        cpe_state=cpe_state,
        unknown_version=unknown_version,
        offset=offset,
        limit=limit,
    )
    return CanonicalAssetsPage(**vars(page))


@router.get("/software/facets")
async def read_software_facets(
    q: str = Query("", max_length=200),
    type: list[str] = Query(default_factory=list, max_length=10),
    origin: list[str] = Query(default_factory=list, max_length=10),
    source: list[str] = Query(default_factory=list, max_length=50),
    cpe_state: list[str] = Query(default_factory=list, max_length=10),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, list[dict[str, Any]]]:
    """Each value the software list filters on with its software count, given the search and the other filters (#5261)."""
    from app.services.inventory.software_store import FACET_FIELDS, software_facets

    org = await _built_store(db)
    if org is None:
        return {name: [] for name in FACET_FIELDS}
    filters = {"type": type, "origin": origin, "source": source, "cpe_state": cpe_state}
    return await software_facets(db, org, q=q, filters=filters)


@router.get("/software/versions/{version_id}/assets", response_model=CanonicalAssetsPage)
async def list_assets_of_software_version(
    version_id: uuid.UUID,
    through_dependencies: bool = Query(True),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> CanonicalAssetsPage:
    """The assets where a software version is present, directly or through a software that depends on it."""
    from app.services.inventory.software_store import assets_of_version

    org = await _built_store(db)
    page = (
        await assets_of_version(
            db, org, version_id, through_dependencies=through_dependencies, offset=offset, limit=limit
        )
        if org is not None
        else None
    )
    if page is None:
        raise HTTPException(status_code=404, detail="Software version not found")
    return CanonicalAssetsPage(**vars(page))


@router.get("/software/export.csv")
async def export_organization_software(
    q: str = Query("", max_length=200),
    # Several values of one filter answer any of them (the Software tab's multi-select filters, #1495 slice 2).
    type: list[str] = Query(default_factory=list, max_length=10),
    vendor: str = Query("", max_length=200),
    source: str = Query("", max_length=80),
    origin: list[str] = Query(default_factory=list, max_length=10),
    cpe_state: list[str] = Query(default_factory=list, max_length=10),
    unknown_version: bool | None = Query(None),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> Response:
    """The organization's software as CSV, with the filters of the list (#1495); formula cells neutralised."""
    from app.core.utils import build_content_disposition
    from app.services.inventory.software_store import CSV_COLUMNS, software_csv

    org = await _built_store(db)
    if org is not None:
        body = await software_csv(
            db,
            org,
            q=q,
            software_type=type,
            vendor=vendor,
            source=source,
            origin=origin,
            cpe_state=cpe_state,
            unknown_version=unknown_version,
        )
    else:
        body = ",".join(CSV_COLUMNS) + "\n"
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": build_content_disposition("software.csv"),
            "Cache-Control": "private, no-store",
        },
    )


class SoftwareCreateRequest(BaseModel):
    vendor: str = Field(default="", max_length=200)
    product: str = Field(min_length=1, max_length=200)
    #: The name shown; empty: ``vendor product``.
    name: str = Field(default="", max_length=300)
    type: str = Field(default="application", max_length=30)
    description: str = Field(default="", max_length=2000)
    #: A CPE 2.3 the administrator sets; it wins over every source.
    cpe: str = Field(default="", max_length=300)
    purl: str = Field(default="", max_length=500)
    #: The version the organization runs (the Add a software form, #5261); empty: none recorded.
    version: str = Field(default="", max_length=100)


class SoftwareUpdateRequest(BaseModel):
    """The fields to change; a synced software takes ``cpe_override`` only (an empty one clears it)."""

    name: str | None = Field(default=None, max_length=300)
    type: str | None = Field(default=None, max_length=30)
    description: str | None = Field(default=None, max_length=2000)
    purl: str | None = Field(default=None, max_length=500)
    cpe_override: str | None = Field(default=None, max_length=300)


class SoftwareAttachRequest(BaseModel):
    asset_id: uuid.UUID
    #: The version installed; empty is ``unknown``.
    version: str = Field(default="", max_length=100)


def _software_http_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(exc, "status", 422), detail=str(exc))


async def _audit_software(
    db: AsyncSession, admin: User, action: str, entity_id: Any, summary: str, details: dict[str, Any]
) -> None:
    from app.services.audit import log_audit

    await log_audit(
        db,
        user=admin,
        action=action,
        entity_type="organization_context",
        entity_id=entity_id,
        entity_name="software",
        summary=summary,
        details=details,
    )


@router.post("/software", status_code=201)
async def create_organization_software(
    body: SoftwareCreateRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Type a software by hand (administrators, audited); 409 when the vendor and product exist, 422 a bad CPE or type."""
    from app.services.inventory.software_store import SoftwareError, create_software

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="No organization profile yet")
    try:
        soft = await create_software(
            db,
            org,
            vendor=body.vendor,
            product=body.product,
            name=body.name,
            software_type=body.type,
            description=body.description,
            cpe=body.cpe,
            purl=body.purl,
            version=body.version,
        )
    except SoftwareError as exc:
        await db.rollback()
        raise _software_http_error(exc) from None
    await _audit_software(
        db,
        admin,
        "create",
        soft["id"],
        f"Software {soft['name']} typed by hand",
        {k: soft[k] for k in ("vendor", "product", "type", "cpe_override")},
    )
    await db.commit()
    return soft


@router.patch("/software/{software_id}")
async def update_organization_software(
    software_id: uuid.UUID,
    body: SoftwareUpdateRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Change a software (administrators, audited); a synced one takes its CPE override only (422 otherwise)."""
    from app.services.inventory.software_store import SoftwareError, update_software

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="Software not found")
    try:
        soft, changed = await update_software(db, org, software_id, body.model_dump(exclude_none=True))
    except SoftwareError as exc:
        await db.rollback()
        raise _software_http_error(exc) from None
    if changed:
        await _audit_software(
            db, admin, "update", software_id, f"Software {soft['name']} changed: " + ", ".join(changed), changed
        )
    await db.commit()
    return soft


@router.delete("/software/{software_id}", status_code=204)
async def delete_organization_software(
    software_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> None:
    """Delete a hand-typed software and its hand attachments (administrators, audited); 422 for a synced one."""
    from app.services.inventory.asset_store import rebuild_from_profile
    from app.services.inventory.software_store import SoftwareError, delete_software

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="Software not found")
    try:
        gone = await delete_software(db, org, software_id)
    except SoftwareError as exc:
        await db.rollback()
        raise _software_http_error(exc) from None
    if gone["detached"]:
        await rebuild_from_profile(db, org)
    await _audit_software(
        db,
        admin,
        "delete",
        software_id,
        f"Software {gone['name']} deleted",
        {"vendor": gone["vendor"], "product": gone["product"], "detached": gone["detached"]},
    )
    await db.commit()


@router.post("/software/{software_id}/installations", status_code=201)
async def attach_organization_software(
    software_id: uuid.UUID,
    body: SoftwareAttachRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Attach a hand-typed software to an asset at a version (administrators, audited); kept across rebuilds."""
    from app.services.inventory.asset_store import rebuild_from_profile
    from app.services.inventory.software_store import SoftwareError, attach_software

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="Software not found")
    try:
        result = await attach_software(
            db, org, software_id, body.asset_id, version=body.version, author_user_id=admin.id
        )
    except SoftwareError as exc:
        await db.rollback()
        raise _software_http_error(exc) from None
    if result["added"]:
        await rebuild_from_profile(db, org)
        await _audit_software(
            db,
            admin,
            "configure",
            software_id,
            f"Software attached to an asset at version {result['version']}",
            result,
        )
    await db.commit()
    return result


@router.delete("/software/{software_id}/installations/{asset_id}", status_code=204)
async def detach_organization_software(
    software_id: uuid.UUID,
    asset_id: uuid.UUID,
    version: str = Query("", max_length=100),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> None:
    """Remove a hand attachment from an asset (every version when ``version`` is empty; administrators, audited)."""
    from app.services.inventory.asset_store import rebuild_from_profile
    from app.services.inventory.software_store import SoftwareError, detach_software

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="Software not found")
    try:
        removed = await detach_software(db, org, software_id, asset_id, version=version)
    except SoftwareError as exc:
        await db.rollback()
        raise _software_http_error(exc) from None
    await rebuild_from_profile(db, org)
    await _audit_software(
        db,
        admin,
        "configure",
        software_id,
        f"Software detached from an asset: {removed} installation(s)",
        {"asset_id": str(asset_id), "version": version or None, "removed": removed},
    )
    await db.commit()


@router.get("/software/{software_id}")
async def get_organization_software(
    software_id: uuid.UUID,
    installations_offset: int = Query(0, ge=0),
    installations_limit: int = Query(100, ge=1, le=200),
    installations_q: str = Query("", max_length=200),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One software: its versions with asset counts, its installations (searchable by asset name), what it depends on and what uses it."""
    from app.services.inventory.software_store import get_software

    org = await _built_store(db)
    found = (
        await get_software(
            db,
            org,
            software_id,
            installations_offset=installations_offset,
            installations_limit=installations_limit,
            installations_q=installations_q,
        )
        if org is not None
        else None
    )
    if found is None:
        raise HTTPException(status_code=404, detail="Software not found")
    return found


class AssetDecisionRecord(BaseModel):
    source: str = Field(min_length=1, max_length=80)
    external_id: str = Field(min_length=1, max_length=200)


class AssetDecisionRequest(BaseModel):
    #: ``merge``: the records are one asset; ``split``: the two records are never one asset.
    kind: Literal["merge", "split"]
    records: list[AssetDecisionRecord] = Field(min_length=2, max_length=50)
    reason: str = Field(default="", max_length=500)


@router.get("/assets/decisions")
async def list_asset_decisions(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The administrators' merge and split decisions the store applies, newest first."""
    from app.services.inventory.asset_store import list_decisions

    org = await _built_store(db)
    return {"items": await list_decisions(db, org) if org is not None else []}


@router.post("/assets/decisions", status_code=201)
async def record_asset_decision(
    body: AssetDecisionRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Merge source records into one asset, or keep two apart (administrators, audited)."""
    from app.services.audit import log_audit
    from app.services.inventory.asset_store import DecisionError, decision_dict, record_decision

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="No organization profile yet")
    try:
        row = await record_decision(
            db,
            org,
            kind=body.kind,
            records=[r.model_dump() for r in body.records],
            reason=body.reason,
            author_user_id=admin.id,
        )
    except DecisionError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    labels = [f"{r['source']}:{r['external_id']}" for r in row.records]
    await log_audit(
        db,
        user=admin,
        action="configure",
        entity_type="organization_context",
        entity_id=row.id,
        entity_name="asset_decision",
        summary=f"Asset {row.kind}: " + ", ".join(labels),
        details={"kind": row.kind, "records": row.records, "reason": row.reason},
    )
    await db.commit()
    return decision_dict(row)


@router.delete("/assets/decisions/{decision_id}", status_code=204)
async def remove_asset_decision(
    decision_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> None:
    """Drop a merge or split: the keys decide again (administrators, audited)."""
    from app.services.audit import log_audit
    from app.services.inventory.asset_store import remove_decision

    org = await _built_store(db)
    row = await remove_decision(db, org, decision_id) if org is not None else None
    if row is None:
        raise HTTPException(status_code=404, detail="Decision not found")
    await log_audit(
        db,
        user=admin,
        action="delete",
        entity_type="organization_context",
        entity_id=decision_id,
        entity_name="asset_decision",
        summary=f"Asset {row.kind} removed: "
        + ", ".join(f"{r['source']}:{r['external_id']}" for r in row.records or []),
        details={"kind": row.kind, "records": row.records},
    )
    await db.commit()


# ── Row APIs on the asset records (#1543): one row in, one row out, never the profile ──


class AssetRecordRequest(BaseModel):
    """An asset row as the profile's ``AssetEntry`` takes it (validated by the record service)."""

    model_config = {"extra": "allow"}

    name: str = Field(min_length=1, max_length=300)


class AssetRecordPatchRequest(BaseModel):
    """The fields to change on one record; ``source`` and ``external_id`` never move."""

    model_config = {"extra": "allow"}


class AssetRecordBatchRequest(BaseModel):
    #: Rows matched on ``(source, external_id)``: an unknown pair is created, a different row updated.
    rows: list[dict[str, Any]] = Field(max_length=10_000)


class AssetRecordBulkDeleteRequest(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=1000)


class AssetRecordBulkUpdateRequest(BaseModel):
    """The same fields set on several records in one write (#4129)."""

    ids: list[uuid.UUID] = Field(min_length=1, max_length=1000)
    patch: dict[str, Any] = Field(min_length=1)


class AssetGroupRequest(BaseModel):
    model_config = {"extra": "allow"}


class PrimaryAssetLinksRequest(BaseModel):
    #: The asset record and asset group names the primary asset covers (replaces its links).
    names: list[str] = Field(default_factory=list, max_length=1000)


class AssetChangesRestoreRequest(BaseModel):
    change_ids: list[int] = Field(min_length=1, max_length=1000)


def _record_http_error(exc: Exception) -> HTTPException:
    from app.services.inventory.asset_records import RecordNotFoundError, StaleRowError

    if isinstance(exc, RecordNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, StaleRowError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


def _if_match(value: str | None) -> int | None:
    """The row version an ``If-Match`` header names (``"3"`` or ``W/"3"``); absent: no check."""
    if value is None or not value.strip():
        return None
    raw = value.strip().removeprefix("W/").strip('"')
    try:
        return int(raw)
    except ValueError:
        raise HTTPException(status_code=422, detail="If-Match: a row version number") from None


async def _write_org(db: AsyncSession) -> uuid.UUID:
    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="No organization profile yet")
    return org


async def _audit_rows(
    db: AsyncSession, admin: User, action: str, entity_id: Any, entity_name: str, summary: str, details: dict[str, Any]
) -> None:
    from app.services.audit import log_audit

    await log_audit(
        db,
        user=admin,
        action=action,
        entity_type="organization_context",
        entity_id=entity_id,
        entity_name=entity_name,
        summary=summary[:500],
        details=details,
    )


async def _signals_to_check(db: AsyncSession, org: uuid.UUID, written: list[Any]) -> int | None:
    """How many signals the scope gate decides again after a write on the records *written* (#7355); ``None``: not counted."""
    from app.services.ctem.scoping.changed_recheck import count_held_on

    return await count_held_on(db, org, [r.id for r in written if r.signals_due_at is not None])


def _actor(admin: User) -> str:
    return f"form:{admin.id}"


@router.post("/assets", status_code=201)
async def create_asset_record(
    body: AssetRecordRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Add one asset by hand (administrators, audited); 422 names the bad field or the missing group."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    try:
        record = await records.create_record(db, org, body.model_dump(), origin="form", actor=_actor(admin))
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    out = records.record_out(record)
    await _audit_rows(db, admin, "create", record.id, "asset", f"Asset {record.name} added", {"source": record.source})
    await db.commit()
    return out


@router.get("/editable-fields")
async def list_editable_fields(_user: User = Depends(get_current_user)) -> dict[str, list[str]]:
    """The fields a person may set on a synced asset or asset group (#7355); a row entered by hand takes them all.

    The one list the form, the bulk edit and the write refusals read.
    """
    from app.services.inventory.platform_import import person_fields

    return {"assets_exposure": list(person_fields("assets")), "asset_groups": list(person_fields("asset_groups"))}


@router.post("/assets/records/batch")
async def upsert_asset_records(
    body: AssetRecordBatchRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Create or update up to 10,000 rows by ``(source, external_id)``; only the rows that differ are written."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    try:
        result = await records.upsert_records(db, org, body.rows, origin="api", actor=f"api:{admin.id}")
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    counts = result.as_dict()
    if result.created or result.updated:
        await _audit_rows(db, admin, "update", None, "assets", f"Asset rows written: {counts}", counts)
    await db.commit()
    return counts


@router.patch("/assets/records/{record_id}")
async def update_asset_record(
    record_id: uuid.UUID,
    body: AssetRecordPatchRequest,
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Change one asset record (administrators, audited); 409 on a stale ``If-Match``, 422 on a synced field."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    changes = body.model_dump()
    try:
        record = await records.update_record(
            db, org, record_id, changes, origin="form", actor=_actor(admin), if_match=_if_match(if_match)
        )
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    out = {**records.record_out(record), "signals_to_check": await _signals_to_check(db, org, [record])}
    await _audit_rows(
        db, admin, "update", record.id, "asset", f"Asset {record.name} changed: " + ", ".join(sorted(changes)), {}
    )
    await db.commit()
    return out


@router.delete("/assets/records/{record_id}", status_code=204)
async def delete_asset_record(
    record_id: uuid.UUID,
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> Response:
    """Delete one asset record (administrators, audited); its identity cluster alone is re-matched."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    try:
        record = await records.get_record(db, org, record_id)
        name = record.name
        await records.delete_records(
            db, org, [record_id], origin="form", actor=_actor(admin), if_match=_if_match(if_match)
        )
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    await _audit_rows(db, admin, "delete", record_id, "asset", f"Asset {name} deleted", {})
    await db.commit()
    return Response(status_code=204)


@router.post("/assets/bulk-update")
async def bulk_update_asset_records(
    body: AssetRecordBulkUpdateRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Set the same fields on up to 1,000 asset records in one write (administrators, audited, #4129).

    One lock and one cluster refresh for the whole selection; a record that refuses the change (a field its sync
    sends) is answered in ``refused`` with its reason, the others are written.
    """
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    try:
        written, refused = await records.update_records(
            db, org, body.ids, body.patch, origin="form", actor=_actor(admin)
        )
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    if written:
        await _audit_rows(
            db,
            admin,
            "update",
            None,
            "assets",
            f"{len(written)} assets changed: " + ", ".join(sorted(body.patch)),
            {"ids": [str(r.id) for r in written]},
        )
    to_check = await _signals_to_check(db, org, written)
    await db.commit()
    return {
        "written": len(written),
        "refused": refused,
        "records": [records.record_out(r) for r in written],
        "signals_to_check": to_check,
    }


@router.post("/assets/bulk-delete")
async def bulk_delete_asset_records(
    body: AssetRecordBulkDeleteRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Delete up to 1,000 asset records in one call (an id of another organization is skipped)."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    try:
        gone = await records.delete_records(db, org, body.ids, origin="form", actor=_actor(admin))
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    await _audit_rows(
        db, admin, "delete", None, "assets", f"{len(gone)} assets deleted", {"ids": [str(i) for i in gone]}
    )
    await db.commit()
    return {"removed": [str(i) for i in gone]}


@router.get("/assets/records/{record_id}")
async def get_asset_record(
    record_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One asset record with its row version (what ``If-Match`` takes) and the asset groups of its asset (#7355)."""
    from app.services.inventory import asset_records as records
    from app.services.inventory import asset_store

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="No asset record with this id")
    try:
        record = await records.get_record(db, org, record_id)
    except records.RecordError as exc:
        raise _record_http_error(exc) from None
    groups = await asset_store.asset_groups(db, org, record.asset_id) if record.asset_id else []
    return {**records.record_out(record), "groups": groups}


@router.get("/asset-groups")
async def list_asset_groups(
    source: list[str] = Query(default_factory=list, max_length=50),
    environment: list[str] = Query(default_factory=list, max_length=50),
    internet_facing: list[str] = Query(default_factory=list, max_length=10),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Every asset group with its id, row version and asset count (what the row APIs take), filtered (#5261)."""
    from app.services.inventory import asset_records as records

    org = await _built_store(db)
    filters = {"source": source, "environment": environment, "internet_facing": internet_facing}
    return {"items": await records.groups_out(db, org, filters=filters) if org is not None else []}


@router.get("/asset-groups/facets")
async def read_asset_group_facets(
    source: list[str] = Query(default_factory=list, max_length=50),
    environment: list[str] = Query(default_factory=list, max_length=50),
    internet_facing: list[str] = Query(default_factory=list, max_length=10),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, list[dict[str, Any]]]:
    """Each value the asset group list filters on with its group count, given the other filters (#5261)."""
    from app.services.inventory import asset_records as records

    org = await _built_store(db)
    if org is None:
        return {name: [] for name in records.GROUP_FACET_FIELDS}
    filters = {"source": source, "environment": environment, "internet_facing": internet_facing}
    return await records.group_facets(db, org, filters=filters)


@router.post("/asset-groups", status_code=201)
async def create_asset_group(
    body: AssetGroupRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Add an asset group (administrators, audited); the records that name it join it."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    try:
        group = await records.upsert_group(db, org, body.model_dump(), origin="form", actor=_actor(admin))
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    out = records.group_out(group)
    await _audit_rows(db, admin, "create", group.id, "asset_group", f"Asset group {group.name} added", {})
    await db.commit()
    return out


@router.patch("/asset-groups/{group_id}")
async def update_asset_group(
    group_id: uuid.UUID,
    body: AssetGroupRequest,
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Change an asset group (administrators, audited); 409 on a stale ``If-Match``."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    try:
        group = await records.upsert_group(
            db,
            org,
            body.model_dump(),
            origin="form",
            actor=_actor(admin),
            group_id=group_id,
            if_match=_if_match(if_match),
        )
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    out = records.group_out(group)
    await _audit_rows(db, admin, "update", group.id, "asset_group", f"Asset group {group.name} changed", {})
    await db.commit()
    return out


@router.delete("/asset-groups/{group_id}", status_code=204)
async def delete_asset_group(
    group_id: uuid.UUID,
    if_match: str | None = Header(default=None, alias="If-Match"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> Response:
    """Delete an asset group; its assets stay and lose the group (each change logged)."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    try:
        group = await records.get_group(db, org, group_id)
        name = group.name
        await records.delete_group(db, org, group_id, origin="form", actor=_actor(admin), if_match=_if_match(if_match))
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    await _audit_rows(db, admin, "delete", group_id, "asset_group", f"Asset group {name} deleted", {})
    await db.commit()
    return Response(status_code=204)


@router.get("/asset-groups/{group_id}")
async def get_asset_group(
    group_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One asset group (#1556): its row, its distinct asset count and the members its source named but the inventory lacks."""
    from app.services.inventory import asset_records as records

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="No asset group with this id")
    try:
        group = await records.get_group(db, org, group_id)
    except records.RecordError as exc:
        raise _record_http_error(exc) from None
    return await records.group_detail(db, org, group)


@router.get("/asset-groups/{group_id}/members")
async def list_asset_group_members(
    group_id: uuid.UUID,
    limit: int = Query(default=100, ge=1, le=1000),
    after_name: str | None = Query(default=None, max_length=200),
    after_id: uuid.UUID | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One keyset page of a group's member records (#1556), each with who put it there (``via``).

    Pass the last item's ``name_key`` and ``id`` as ``after_name`` and ``after_id``
    for the next page; ``next`` is null on the last one.
    """
    from app.services.inventory import asset_records as records

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="No asset group with this id")
    try:
        group = await records.get_group(db, org, group_id)
    except records.RecordError as exc:
        raise _record_http_error(exc) from None
    after = (after_name, after_id) if after_name is not None and after_id is not None else None
    page = await records.group_members(db, org, group.id, limit=limit + 1, after=after)
    items = [{**records.record_out(r), "name_key": r.name_key, "via": via} for r, via in page[:limit]]
    last = items[-1] if len(page) > limit and items else None
    return {
        "group": records.group_out(group),
        "items": items,
        "next": {"after_name": last["name_key"], "after_id": last["id"]} if last else None,
    }


FindingSort = Literal["finding", "kind", "severity", "state", "source", "first_seen", "last_seen"]
#: The kind and severity filters of the asset and asset group findings tables (#5284), as the table offers them.
FindingKindFilter = Literal["vulnerability", "misconfiguration", "code_flaw", "secret", "exposure"]
FindingSeverityFilter = Literal["critical", "high", "medium", "low"]
FindingStateFilter = Literal["open", "fixed", "ignored", "deleted"]


async def _findings_reader(db: AsyncSession, user: User) -> None:
    """#5204: the findings of an asset are CTEM data: XTM One mode and a CTEM read right, as the findings API reads."""
    from app.api.v1.exposure_findings import require_ctem_reader

    await require_ctem_reader(db=db, user=user)


@router.get("/assets/{asset_id}/findings")
async def list_asset_findings(
    asset_id: uuid.UUID,
    state: list[FindingStateFilter] = Query(default=[]),
    kind: list[FindingKindFilter] = Query(default=[]),
    severity: list[FindingSeverityFilter] = Query(default=[]),
    q: str = Query(default="", max_length=100),
    sort: FindingSort | None = Query(default=None),
    order: Literal["asc", "desc"] = Query(default="asc"),
    limit: int = Query(default=25, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One page of the exposure findings on one inventory asset (#5204): open first, newest sighting first.

    ``state`` narrows the page and its ``total``; ``counts`` (one per state) stay those of the whole asset.
    """
    from sqlalchemy import select

    from app.models.organization_asset import OrganizationAsset
    from app.services import exposure_finding_assets

    await _findings_reader(db, user)
    org = await _built_store(db)
    if (
        org is None
        or (
            await db.execute(
                select(OrganizationAsset.id).where(
                    OrganizationAsset.organization_id == org, OrganizationAsset.id == asset_id
                )
            )
        ).scalar()
        is None
    ):
        raise HTTPException(status_code=404, detail="Asset not found")
    return await exposure_finding_assets.list_for_assets(
        db,
        org,
        asset_id,
        states=state,
        kinds=kind,
        severities=severity,
        q=q,
        sort=sort or "",
        order=order,
        limit=limit,
        offset=offset,
    )


@router.get("/asset-groups/{group_id}/findings")
async def list_asset_group_findings(
    group_id: uuid.UUID,
    state: list[FindingStateFilter] = Query(default=[]),
    kind: list[FindingKindFilter] = Query(default=[]),
    severity: list[FindingSeverityFilter] = Query(default=[]),
    q: str = Query(default="", max_length=100),
    sort: FindingSort | None = Query(default=None),
    order: Literal["asc", "desc"] = Query(default="asc"),
    limit: int = Query(default=25, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One page of the exposure findings on every inventory asset of one asset group (#5204), joined on the link."""
    from app.services import exposure_finding_assets
    from app.services.inventory import asset_records as records
    from app.services.inventory.asset_store import assets_in_groups

    await _findings_reader(db, user)
    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="No asset group with this id")
    try:
        group = await records.get_group(db, org, group_id)
    except records.RecordError as exc:
        raise _record_http_error(exc) from None
    return await exposure_finding_assets.list_for_assets(
        db,
        org,
        assets_in_groups(org, [group.id]),
        states=state,
        kinds=kind,
        severities=severity,
        q=q,
        sort=sort or "",
        order=order,
        limit=limit,
        offset=offset,
    )


@router.get("/primary-assets/link-counts")
async def list_primary_asset_link_counts(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """How many assets and groups support each primary asset, by source (#1978 S2).

    ``items`` maps a primary asset's key (its name, whitespace collapsed and
    case-folded) to ``{total, manual, opencrq, rule}``; a primary asset with no
    link is absent. The links a sync wrote count here, so the Assets column of
    the primary assets table shows them; the profile's ``asset_names`` holds
    only the names a person typed.
    """
    from app.services.inventory import asset_records as records

    org = await _built_store(db)
    if org is None:
        return {"items": {}}
    counts = await records.primary_asset_link_counts(db, org)
    link_sources = ("manual", *sources_of("primary_assets"), "rule")
    return {
        "items": {
            key: {"total": sum(by_source.values()), **{s: by_source.get(s, 0) for s in link_sources}}
            for key, by_source in counts.items()
        }
    }


@router.get("/primary-assets/{primary_asset}")
async def get_primary_asset(
    primary_asset: str,
    q: str = Query("", max_length=200),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    through: str = Query("", max_length=100),
    source: str = Query("", max_length=100),
    sort: str = Query("name", max_length=20),
    direction: str = Query("asc", pattern="^(asc|desc)$"),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One primary asset's page (#1980 S2): its profile entry and a page of the assets that support it.

    ``primary_asset`` is the profile entry as stored (criticality, owner,
    business service, source); ``supporters`` is one page of the records linked
    to it directly or through an asset group, searched on ``q`` (name or group),
    with ``total`` and the whole primary asset's ``counts`` by path and source.
    ``through`` and ``source`` are lists of values (comma between them) the rows
    are filtered on; ``sort`` is ``name`` or ``criticality``, ``direction``
    ``asc`` or ``desc``. 404 when no primary asset of the profile has that name.
    """
    from app.services.ctem.assets.primary_assets import SUPPORTERS_SORTS, primary_asset_supporters

    if sort not in SUPPORTERS_SORTS:
        raise HTTPException(status_code=422, detail=f"sort must be one of {', '.join(SUPPORTERS_SORTS)}")

    current = await org_context.current_version(db)
    wanted = " ".join(primary_asset.split()).casefold()
    entry = next(
        (
            dict(j)
            for j in org_context.profile_json(current).get("primary_assets") or []
            if isinstance(j, dict) and " ".join(str(j.get("name") or "").split()).casefold() == wanted
        ),
        None,
    )
    if entry is None:
        raise HTTPException(status_code=404, detail=f"No primary asset is named '{primary_asset}'")
    org = await _built_store(db)
    supporters = (
        await primary_asset_supporters(
            db,
            org,
            str(entry.get("name") or primary_asset),
            q=q,
            offset=offset,
            limit=limit,
            through=tuple(v for v in (p.strip() for p in through.split(",")) if v),
            sources=tuple(v for v in (p.strip() for p in source.split(",")) if v),
            sort=sort,
            descending=direction == "desc",
        )
        if org is not None
        else {
            "items": [],
            "total": 0,
            "offset": offset,
            "limit": limit,
            "counts": {"total": 0, "through": {}, "source": {}},
        }
    )
    return {"primary_asset": entry, "supporters": supporters}


@router.put("/primary-assets/{primary_asset}/links")
async def set_primary_asset_asset_links(
    primary_asset: str,
    body: PrimaryAssetLinksRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Replace the assets and groups a primary asset covers; 422 names the ones that match nothing."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    current = await org_context.current_version(db)
    pa_rows = {
        str(j.get("name") or "").strip().lower()
        for j in org_context.profile_json(current).get("primary_assets") or []
        if isinstance(j, dict)
    }
    if primary_asset.strip().lower() not in pa_rows:
        raise HTTPException(status_code=404, detail=f"No primary asset is named '{primary_asset}'")
    missing = await records.set_primary_asset_links(db, org, primary_asset, body.names)
    if missing:
        await db.rollback()
        raise HTTPException(status_code=422, detail="No asset or asset group is named: " + ", ".join(missing))
    await _audit_rows(
        db,
        admin,
        "update",
        None,
        "primary_asset_links",
        f"Primary asset {primary_asset} covers {len(body.names)} items",
        {},
    )
    await db.commit()
    return {"primary_asset": primary_asset, "names": body.names}


@router.get("/changes")
async def list_asset_changes(
    entity_id: uuid.UUID | None = None,
    since: datetime | None = None,
    before_id: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """The asset and group change log, newest first (one record or group with *entity_id*); page with *before_id*."""
    from app.services.inventory import asset_records as records

    org = await _built_store(db)
    items = (
        await records.changes(db, org, entity_id=entity_id, since=since, before_id=before_id, limit=limit)
        if org is not None
        else []
    )
    return {"items": items, "next_before_id": items[-1]["id"] if len(items) == limit else None}


@router.post("/changes/restore")
async def restore_asset_changes(
    body: AssetChangesRestoreRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Undo record changes by id: a delete comes back, an update gets its old fields, a create goes."""
    from app.services.inventory import asset_records as records

    org = await _write_org(db)
    try:
        result = await records.restore(db, org, body.change_ids, actor=f"restore:{admin.id}")
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    counts = result.as_dict()
    await _audit_rows(
        db, admin, "update", None, "assets", f"Asset changes restored: {counts}", {"changes": body.change_ids}
    )
    await db.commit()
    return counts


class AssetSbomImportResponse(BaseModel):
    id: str
    #: ``cyclonedx`` or ``spdx``.
    format: str
    #: What the document describes; importing the same document again replaces it.
    document: str
    components: int
    #: The CycloneDX ``cryptographic-asset`` components stored in the asset's crypto inventory (#4073).
    crypto_components: int = 0
    unknown_versions: int
    bundled: int
    #: True: the same document was imported before on this asset and is replaced.
    replaced: bool


@router.post("/assets/{asset_id}/sbom", response_model=AssetSbomImportResponse, status_code=201)
async def import_asset_sbom(
    asset_id: uuid.UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AssetSbomImportResponse:
    """Import a CycloneDX or SPDX JSON SBOM on an asset: its components join the asset's software (source ``sbom``).

    A CycloneDX 1.6 CBOM's ``cryptographic-asset`` components (algorithms, keys, certificates,
    protocols) join the asset's crypto inventory instead (source ``cbom``, #4073), on its host key.
    Administrators, audited. The same document again replaces its components;
    another document adds to them. 404: unknown asset; 422: a file refused
    (not JSON, not CycloneDX or SPDX, over 10,000 components or 20 MB).
    """
    from app.services import sbom_parser
    from app.services.audit import log_audit
    from app.services.inventory.asset_store import SbomImportError, import_sbom

    data = await file.read(sbom_parser.MAX_BYTES + 1)
    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    try:
        result = await import_sbom(db, org, asset_id, data=data, file_name=file.filename or "", author_user_id=admin.id)
    except SbomImportError as exc:
        await db.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except sbom_parser.SbomError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await log_audit(
        db,
        user=admin,
        action="configure",
        entity_type="organization_context",
        entity_id=asset_id,
        entity_name="asset_sbom",
        summary=(
            f"SBOM {result['document']} imported on an asset: {result['components']} component(s), "
            f"{result['crypto_components']} cryptographic component(s)"
        ),
        details={k: result[k] for k in ("format", "document", "components", "crypto_components", "replaced")},
    )
    await db.commit()
    return AssetSbomImportResponse(**result)


class OwnerRequest(BaseModel):
    """The owner a person sets on an asset or an asset group (#5150): a user or a group, or none to clear it."""

    user_id: uuid.UUID | None = None
    group_id: uuid.UUID | None = None


@router.post("/assets/owners/effective")
async def effective_asset_owners(
    asset_ids: list[uuid.UUID] = Body(..., embed=True, max_length=500),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The effective owner of each asset (#5150): set on it, else its smallest owned group's, else the default.

    Every inventory reader reads it, administrator or not; each owner and contributor carries its name
    (a person's full name and email, a team's name and member count, #5152) so a reader without the
    user directory or the groups list still sees who owns the asset.
    """
    from app.services.inventory import asset_owners as owners

    org = await _built_store(db)
    if org is None:
        return {"items": {}}
    found = await owners.effective_owners(db, org, asset_ids)
    return {"items": await owners.labelled_owners(db, found)}


@router.post("/asset-groups/owners")
async def asset_group_owners(
    group_ids: list[uuid.UUID] = Body(..., embed=True, max_length=500),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The owner set on each asset group of a list page (#5310), with its name; ``null`` for a group with none.

    The Asset groups list reads it in one call, so its Owner column says what the group page says, never the
    owner text a source synced (that text is only a suggestion). Every inventory reader reads it.
    """
    from app.services.inventory import asset_owners as owners

    org = await _built_store(db)
    if org is None:
        return {"items": {}}
    return {"items": await owners.group_owners(db, org, group_ids)}


@router.get("/asset-groups/{group_id}/owner")
async def asset_group_owner(
    group_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The owner set on one asset group (#5152), with its name; ``owner`` is ``null`` when none is set.

    Every inventory reader reads it, administrator or not.
    """
    from app.services.inventory import asset_owners as owners

    org = await _built_store(db)
    if org is None:
        return {"owner": None}
    return {"owner": await owners.group_owner(db, org, group_id)}


@router.get("/assets/owners/unresolved")
async def unresolved_asset_owners(
    q: str = Query("", max_length=200),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    sort: str = Query("text", max_length=20),
    direction: str = Query("asc", pattern="^(asc|desc)$"),
    source: list[str] = Query(default_factory=list, max_length=50),
    kind: list[str] = Query(default_factory=list, max_length=2),
    dismissed: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """One page of the suggested owner texts no user or group matched, for an administrator to map (#5150, #5393).

    Paged, searched, filtered and sorted on the server; only suggestions whose asset or asset group still exists.
    ``total`` counts every match, ``facets`` the matches per source and per subject kind, ``dismissed_total`` the
    dismissed suggestions; ``dismissed=true`` lists those instead of the open ones.
    """
    from app.services.inventory import asset_owners as owners

    org = await _built_store(db)
    if org is None:
        return {"items": [], "total": 0, "facets": {"source": {}, "kind": {}}, "dismissed_total": 0}
    return await owners.unresolved_owners(
        db,
        org,
        offset=offset,
        limit=limit,
        q=q,
        sort=sort,
        direction=direction,
        sources=source,
        kinds=[k for k in kind if k in ("asset", "asset_group")],
        dismissed=dismissed,
    )


class UnresolvedSubject(BaseModel):
    """One suggestion of the Suggested owners table, by its subject."""

    subject_kind: Literal["asset", "asset_group"]
    subject_key: str = Field(..., min_length=1, max_length=64)


class UnresolvedBulkRequest(BaseModel):
    """A bulk action on the suggested owners (#5393): on the rows named, or on every match of the table's filters.

    ``action``: ``set_owner`` (the user or group given, on each asset or group), ``dismiss`` (with an optional
    ``reason``) or ``restore`` (a dismissed suggestion back in the list). ``subjects`` names the rows; omitted,
    every match of ``q``, ``source`` and ``kind`` is taken (dismissed ones for ``restore``).
    """

    action: Literal["set_owner", "dismiss", "restore"]
    subjects: list[UnresolvedSubject] | None = Field(default=None, max_length=1000)
    q: str = Field("", max_length=200)
    source: list[str] = Field(default_factory=list, max_length=50)
    kind: list[Literal["asset", "asset_group"]] = Field(default_factory=list, max_length=2)
    user_id: uuid.UUID | None = None
    group_id: uuid.UUID | None = None
    reason: str = Field("", max_length=200)


@router.post("/assets/owners/unresolved/bulk")
async def unresolved_asset_owners_bulk(
    body: UnresolvedBulkRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Set one owner on, dismiss or restore several suggested owners at once (#5393; administrators).

    Answers ``{"written": N}``: the suggestions the action changed, only those listed now (a row another
    administrator mapped meanwhile is skipped).
    """
    from app.services.audit import log_audit
    from app.services.inventory import asset_owners as owners

    if body.action == "set_owner" and (body.user_id is None) == (body.group_id is None):
        raise HTTPException(status_code=422, detail="set_owner takes a user or a group, one of them")
    org = await _write_org(db)
    subjects = await owners.unresolved_subjects(
        db,
        org,
        subjects=None if body.subjects is None else [(s.subject_kind, s.subject_key) for s in body.subjects],
        q=body.q,
        sources=body.source,
        kinds=body.kind,
        dismissed=body.action == "restore",
    )
    actor = _actor(admin)
    if body.action == "set_owner":
        ref = owners.OwnerRef(user_id=body.user_id, group_id=body.group_id)
        written = await owners.set_owners(db, org, subjects, ref, actor=actor)
        summary = f"Owner of {written} suggested subject(s) set to {ref.kind} {ref.as_dict()['id']}"
    elif body.action == "dismiss":
        written = await owners.dismiss_unresolved(db, org, subjects, actor=actor, reason=body.reason.strip())
        summary = f"{written} suggested owner(s) dismissed"
    else:
        written = await owners.restore_unresolved(db, org, subjects, actor=actor)
        summary = f"{written} suggested owner(s) restored"
    await log_audit(
        db,
        user=admin,
        action="configure",
        entity_type="organization_context",
        entity_name="suggested_owners",
        summary=summary,
        details={"action": body.action, "written": written, "selection": body.subjects is not None},
    )
    await db.commit()
    return {"written": written}


@router.put("/assets/{asset_id}/owner")
async def set_canonical_asset_owner(
    asset_id: uuid.UUID,
    body: OwnerRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Set or clear the owner of one canonical asset by its id (#5152; administrators).

    The inventory knows an asset by its id, the owner row by its canonical key: this resolves one to the
    other and writes through the same path as ``PUT /owners/asset/{key}``.
    """
    from sqlalchemy import select

    from app.models.organization_asset import OrganizationAsset

    org = await _write_org(db)
    key = (
        await db.execute(
            select(OrganizationAsset.canonical_key).where(
                OrganizationAsset.organization_id == org, OrganizationAsset.id == asset_id
            )
        )
    ).scalar_one_or_none()
    if key is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return await set_asset_owner("asset", str(key), body, db, admin)


@router.put("/owners/{subject_kind}/{subject_key}")
async def set_asset_owner(
    subject_kind: str,
    subject_key: str,
    body: OwnerRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Set or clear the owner of an asset (by canonical key) or an asset group (by id) (#5150; administrators)."""
    from app.models.organization_asset_owner import SUBJECT_KINDS
    from app.services.audit import log_audit
    from app.services.inventory import asset_owners as owners

    if subject_kind not in SUBJECT_KINDS:
        raise HTTPException(status_code=422, detail=f"subject_kind must be one of {', '.join(SUBJECT_KINDS)}")
    if body.user_id is not None and body.group_id is not None:
        raise HTTPException(status_code=422, detail="give a user or a group, not both")
    org = await _write_org(db)
    ref = (
        owners.OwnerRef(user_id=body.user_id, group_id=body.group_id)
        if body.user_id is not None or body.group_id is not None
        else None
    )
    key = subject_key[:64]
    row = await owners.set_owner(db, org, subject_kind, key, ref, actor=_actor(admin))
    owner = ref.as_dict() if row is not None and ref is not None else None
    await log_audit(
        db,
        user=admin,
        action="configure",
        entity_type="organization_context",
        entity_name=f"{subject_kind}_owner",
        summary=(
            f"Owner of {subject_kind} {key} set to {owner['kind']} {owner['id']}"
            if owner is not None
            else f"Owner of {subject_kind} {key} cleared"
        ),
        details={"subject_kind": subject_kind, "subject_key": key, "owner": owner},
    )
    await db.commit()
    return {"owner": owner}


@router.get("/assets/{asset_id}")
async def get_canonical_asset(
    asset_id: uuid.UUID,
    software_offset: int = Query(0, ge=0),
    software_limit: int = Query(100, ge=1, le=200),
    software_q: str = Query("", max_length=200),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One canonical asset: each field with the source that set it and every source's value, its records, its software.

    ``software_q`` (#4040): a substring on vendor, product, version or purl narrows the software page and its total.

    ``crypto`` (#3976 slice 5): the cryptographic components the discovery sources stored on it
    (Tenable, Wiz, CrowdStrike, Cloudflare, CBOM), matched on its name and its records' host keys.

    Each record carries ``url`` (#4299): its page in the product it came from, ``null`` when unknown
    (an OpenCRQ record needs its tenant too, #4659).

    ``people`` (#5583): the asset owner and the device user, each ``{name, identity}`` with the inventory
    identity of the same name when one exists (free text otherwise). Informational: the CTEM owner
    (``/asset-owners``) is what routes a case.
    """
    from app.services.ctem.assets.live_devices import stale_since
    from app.services.ctem.surface.crypto_store import components_for_asset
    from app.services.inventory.asset_links import record_bases, with_record_urls
    from app.services.inventory.asset_people import linked_people
    from app.services.inventory.asset_store import get_asset

    org = await _built_store(db)
    found = (
        await get_asset(
            db,
            org,
            asset_id,
            software_offset=software_offset,
            software_limit=software_limit,
            software_q=software_q,
            stale_since=await stale_since(db, org),
        )
        if org is not None
        else None
    )
    if found is None or org is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    found["crypto"] = await components_for_asset(db, org, found.get("name"), found.get("records") or [])
    records = found.get("records") or []
    found["records"] = with_record_urls(records, await record_bases(db, records, str(_user.id)))
    found["people"] = (await linked_people(db, org, {str(asset_id): found.get("fields")})).get(str(asset_id), {})
    return found


@router.post("/opencrq-sync", response_model=OpenCrqSyncResponse)
async def sync_organization_context_with_opencrq(
    body: OpenCrqSyncRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OpenCrqSyncResponse:
    """Reconcile the primary assets with OpenCRQ's supporting assets both ways (administrators).

    A dry run answers the plan; ``apply`` saves the next profile version and
    writes the criticalities to OpenCRQ. 409 when OpenCRQ cannot be read.
    """
    from app.services.inventory.opencrq_primary_assets import run_sync

    try:
        plan, errors = await run_sync(
            db, user_id=admin.id, apply=body.apply, tenant_id=body.tenant_id, min_criticality=body.min_criticality
        )
        if plan is None:
            raise HTTPException(status_code=409, detail="; ".join(errors))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another save came in at the same time. Run the sync again."
        ) from None
    current = await org_context.current_version(db)
    return OpenCrqSyncResponse(
        applied=body.apply,
        plan=plan.summary(),
        errors=errors,
        version=current.version if current else None,
    )


@router.get("/pirs", response_model=OrganizationPirsResponse)
async def list_organization_pirs(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationPirsResponse:
    """The connected OpenCTI's PIRs, by name, for the PIR picker (administrators).

    Read with the administrator's own OpenCTI token; never fails: an OpenCTI
    not connected or without PIRs answers an empty list and the reason, and
    the form keeps the ids typed by hand.
    """
    from app.services.organization.opencti_pirs import backfill_pir_names, list_pirs

    pirs, unavailable, opencti_url = await list_pirs(db, user_id=admin.id)
    if pirs:
        # The lazy backfill (#11589): a profile saved with ids alone gains the names OpenCTI just gave.
        await backfill_pir_names(db, pirs)
    return OrganizationPirsResponse(
        pirs=[OrganizationPir(**row) for row in pirs],
        unavailable=unavailable,  # type: ignore[arg-type]
        opencti_url=opencti_url,
    )


class IntelligencePolicyPir(BaseModel):
    """One PIR of the Intelligence policy (#2435): what OpenCTI says, and the organization's policy on it."""

    id: str
    pir_id: str
    integration_id: str | None
    name: str
    description: str
    pir_type: str
    criteria_summary: str
    question: str
    owner: str
    review_cadence: str
    primary_assets: list[str]
    min_score: int
    enabled: bool
    last_seen_at: str | None
    gone_at: str | None


class IntelligencePolicyReadError(BaseModel):
    """One OpenCTI whose PIRs a refresh could not read, and why."""

    integration_id: str
    integration: str
    reason: str


class IntelligencePolicyCommunityEdition(BaseModel):
    """One connected OpenCTI in Community Edition: it has no PIRs until it is upgraded."""

    integration_id: str
    integration: str


class IntelligencePolicyResponse(BaseModel):
    pirs: list[IntelligencePolicyPir]
    total: int
    #: Set by a refresh: the OpenCTIs it could not read (their rows are kept as they were).
    errors: list[IntelligencePolicyReadError] = Field(default_factory=list)
    #: The OpenCTIs the last refresh found in Community Edition: an invitation on the page, never an error (#7347).
    community_editions: list[IntelligencePolicyCommunityEdition] = Field(default_factory=list)


class IntelligencePolicyPatch(BaseModel):
    """The policy fields of one PIR; a field left out is kept. OpenCTI's own fields are never written here."""

    model_config = ConfigDict(extra="forbid")

    question: str | None = Field(default=None, max_length=1000)
    owner: str | None = Field(default=None, max_length=200)
    review_cadence: str | None = None
    primary_assets: list[str] | None = Field(default=None, max_length=50)
    min_score: int | None = Field(default=None, ge=0, le=100)
    enabled: bool | None = None


def _policy_pir(row: Any) -> IntelligencePolicyPir:
    return IntelligencePolicyPir(
        id=str(row.id),
        pir_id=row.pir_id,
        integration_id=str(row.integration_id) if row.integration_id else None,
        name=row.name or row.pir_id,
        description=row.description or "",
        pir_type=row.pir_type or "",
        criteria_summary=row.criteria_summary or "",
        question=row.question or "",
        owner=row.owner or "",
        review_cadence=row.review_cadence or "",
        primary_assets=list(row.primary_assets or []),
        min_score=int(row.min_score),
        enabled=bool(row.enabled),
        last_seen_at=row.last_seen_at.isoformat() if row.last_seen_at else None,
        gone_at=row.gone_at.isoformat() if row.gone_at else None,
    )


@router.get("/intelligence-policy", response_model=IntelligencePolicyResponse)
async def get_intelligence_policy(
    search: str = "",
    offset: int = 0,
    limit: int = 25,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> IntelligencePolicyResponse:
    """The stored OpenCTI PIRs with the policy on each (#2435), enabled first, searchable, paged."""
    from app.services.organization.pirs import community_editions, list_rows

    rows = await list_rows(db)
    needle = search.strip().casefold()
    if needle:
        rows = [r for r in rows if needle in f"{r.name} {r.pir_id} {r.owner} {r.question}".casefold()]
    offset, limit = max(offset, 0), min(max(limit, 1), 200)
    return IntelligencePolicyResponse(
        pirs=[_policy_pir(r) for r in rows[offset : offset + limit]],
        total=len(rows),
        community_editions=[IntelligencePolicyCommunityEdition(**row) for row in await community_editions(db)],
    )


@router.patch("/intelligence-policy/{row_id}", response_model=IntelligencePolicyPir)
async def patch_intelligence_policy_pir(
    row_id: uuid.UUID,
    body: IntelligencePolicyPatch,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> IntelligencePolicyPir:
    """Write the policy of one PIR (administrators): question, owner, cadence, primary assets, minimum, enabled.

    The next provisioning pass reads it: a PIR disabled here leaves the PIR
    playbook, its row stays. 404 for an unknown row, 422 for a bad value.
    """
    from datetime import UTC, datetime

    from app.models.organization_pir import OrganizationPir
    from app.services.organization.pirs import PirPolicyError, apply_edit

    row = await db.get(OrganizationPir, row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="PIR not found in the Intelligence policy")
    try:
        apply_edit(row, body.model_dump(exclude_none=True), datetime.now(UTC))
    except PirPolicyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await db.commit()
    await db.refresh(row)
    return _policy_pir(row)


@router.post("/intelligence-policy/refresh", response_model=IntelligencePolicyResponse)
async def refresh_intelligence_policy(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> IntelligencePolicyResponse:
    """Read the PIRs of every connected OpenCTI now, as the calling administrator first (administrators).

    The background refresh does it hourly. An OpenCTI that could not be read
    is answered in ``errors`` with the reason, never silently.
    """
    from app.services.organization.pirs import community_editions, list_rows, refresh_all, remember_community

    result = await refresh_all(db, acting_user_id=admin.id)
    await db.commit()
    await remember_community(result["community"])
    rows = await list_rows(db)
    [pir_source] = sources_of("pirs")
    errors = [
        IntelligencePolicyReadError(
            integration_id=integration_id,
            integration=result.get("names", {}).get(integration_id, BY_KEY[pir_source].name),
            reason=reason,
        )
        for integration_id, reason in result.get("errors", {}).items()
    ]
    return IntelligencePolicyResponse(
        pirs=[_policy_pir(r) for r in rows[:25]],
        total=len(rows),
        errors=errors,
        community_editions=[IntelligencePolicyCommunityEdition(**row) for row in await community_editions(db)],
    )


class ImportSourceStatus(BaseModel):
    source: str
    available: bool
    #: Why the platform cannot feed the section (empty when it can).
    reason: str = ""
    #: The reason as a code the dialog words in the user's language: ``not_connected``, ``no_token`` or empty.
    reason_code: str = ""
    #: The filters this source supports for the section.
    filters: list[str]


class ImportSection(BaseModel):
    section: str
    #: The profile field the section writes.
    field: str
    sources: list[ImportSourceStatus]


class ImportSourcesResponse(BaseModel):
    sections: list[ImportSection]


class ImportRequest(BaseModel):
    section: Literal["assets", "asset_groups", "software", "primary_assets", "pirs"]
    source: SourceKey
    filters: dict[str, Any] = {}
    #: The asset type of the batch, for a source without a type taxonomy (OpenCTI Systems).
    batch_type: str = ""
    #: Optional: the profile revision the dialog opened on; another save since is 409.
    revision: int | None = None
    #: Remove the rows this source wrote before that it no longer returns (default: kept).
    remove_gone: bool = False


class ImportPreviewResponse(BaseModel):
    #: The profile revision the import read.
    based_on_revision: int | None
    plan: dict[str, Any]
    applied: bool = False
    version: int | None = None


@router.get("/import/sources", response_model=ImportSourcesResponse)
async def list_organization_import_sources(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> ImportSourcesResponse:
    """Which platform can feed each profile section for this administrator, and why not (#11780)."""
    from app.services.inventory import platform_import as imp

    statuses = await imp.source_statuses(db, user_id=admin.id)
    sections = [
        ImportSection(
            section=section,
            field=imp.SECTION_FIELD[section],
            sources=[
                ImportSourceStatus(
                    source=source,
                    available=statuses[source].available,
                    reason=statuses[source].reason,
                    reason_code=statuses[source].reason_code,
                    filters=list(imp.SOURCE_FILTERS.get((section, source), ())),
                )
                for source in imp.SECTION_SOURCES[section]
            ],
        )
        for section in imp.SECTION_SOURCES
    ]
    return ImportSourcesResponse(sections=sections)


class ImportFilterOption(BaseModel):
    value: str
    label: str
    #: One line about the value, as the source words it (empty when it has none).
    description: str = ""
    #: The category of a subcategory (empty otherwise).
    parent: str = ""


class ImportFilterOptionsResponse(BaseModel):
    #: filter key -> the values the source offers for it, read live.
    options: dict[str, list[ImportFilterOption]]
    #: filter key -> why the source offers none: not_connected, unreadable or no_system_taxonomy (an older OpenCTI).
    unavailable: dict[str, Literal["not_connected", "unreadable", "no_system_taxonomy"]]


@router.get("/import/options", response_model=ImportFilterOptionsResponse)
async def list_organization_import_options(
    section: Literal["assets", "asset_groups", "software", "primary_assets", "pirs"],
    source: SourceKey,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> ImportFilterOptionsResponse:
    """The values each import filter offers in that platform, so the dialog picks instead of typing (#11886)."""
    from app.services.inventory import platform_import as imp

    found = await imp.filter_options(db, user_id=admin.id, section=section, source=source)
    return ImportFilterOptionsResponse(
        options={k: [ImportFilterOption(**o) for o in v] for k, v in found.options.items()},
        unavailable=found.unavailable,
    )


@router.post("/import/apply", response_model=ImportPreviewResponse)
async def apply_organization_import(
    body: ImportRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> ImportPreviewResponse:
    """Import one section from one platform and save it into the profile (#11780).

    The source is read whole, page by page, whatever its size (#3923: no preview
    step, no run cap). A platform that cannot be read is 422 with its reason,
    nothing saved; another save since *revision* (when given) is 409.
    The import dialog starts a background job instead (``POST /import/jobs``, #5216);
    this call stays for the short reads that wait on their answer (the OpenAEV group refresh).
    """
    from app.services.inventory import import_jobs as jobs

    try:
        outcome = await jobs.apply_import(
            db,
            admin,
            section=body.section,
            source=body.source,
            filters=body.filters,
            batch_type=body.batch_type,
            remove_gone=body.remove_gone,
            revision=body.revision,
        )
    except jobs.ImportRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from None
    return ImportPreviewResponse(
        based_on_revision=outcome.based_on_revision,
        plan=outcome.plan.as_dict(),
        applied=outcome.applied,
        version=outcome.version,
    )


class ImportJobRequest(ImportRequest):
    """An import is the run of a sync (#5308): the job saves (or reuses) a Once sync of it, never a run apart."""


class ImportJobResponse(BaseModel):
    """A platform import run in the background (#5216)."""

    id: str
    section: str
    source: str
    #: ``queued``, ``running``, ``done`` or ``failed``.
    state: str
    #: The sync this import runs (#5308): listed in Sources, editable to a schedule.
    sync_id: str | None = None
    queued_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    #: ``{phase, pages, rows, total_rows}`` while it runs, the last one once it ended.
    progress: dict[str, Any] | None = None
    #: ``{new, updated, unchanged, skipped, removed, read, applied, version, duration_seconds, warning?}`` once done.
    result: dict[str, Any] | None = None
    #: Why it failed, in words: the platform's own detail, English, shown in a tooltip.
    error: str | None = None
    #: Why it failed, as a code the UI words per locale (#5221 B4): timeout, interrupted, unreachable, refused,
    #: unexpected; ``None`` unless failed.
    error_code: Literal["timeout", "interrupted", "unreachable", "refused", "unexpected"] | None = None
    started_by_email: str | None = None
    #: False when a run of the same section and source was already in progress: this is that run.
    started: bool = True


@router.post("/import/jobs", response_model=ImportJobResponse, status_code=202)
async def start_organization_import(
    body: ImportJobRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> ImportJobResponse:
    """Start the import of one section from one platform in the background (#5216); answers at once.

    The job reads and saves as :func:`apply_organization_import` does, under a hard timeout, and tells
    the administrator when it ends. A run of the same section and source in progress is answered as is
    (``started`` false): two never overlap. #5308: the import runs a sync, saved Once unless one of the same
    section, source and filters exists; its rows carry the sync's id.
    """
    from app.services.inventory import import_jobs as jobs

    try:
        sync_id = await jobs.save_import_sync(
            db,
            admin,
            section=body.section,
            source=body.source,
            filters=body.filters,
            batch_type=body.batch_type,
            remove_gone=body.remove_gone,
        )
        job, started = await jobs.start(
            admin,
            section=body.section,
            source=body.source,
            filters=body.filters,
            batch_type=body.batch_type,
            remove_gone=body.remove_gone,
            sync_id=sync_id,
        )
    except jobs.ImportRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from None
    return ImportJobResponse(**job, started=started)


@router.post("/import/jobs/{section}/{source}/retry", response_model=ImportJobResponse, status_code=202)
async def retry_organization_import(
    section: str,
    source: str,
    admin: User = Depends(require_admin),
) -> ImportJobResponse:
    """Run the last import of *section* from *source* again, with its filters and choices (#5216 Retry)."""
    from app.services.inventory import import_jobs as jobs

    try:
        job, started = await jobs.retry(admin, section=section, source=source)
    except jobs.ImportRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from None
    return ImportJobResponse(**job, started=started)


async def _import_jobs_reader(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> User:
    """Who follows the imports: the readers of the sources and syncs (``require_sync_reader``, defined below)."""
    return await require_sync_reader(db, user)


@router.get("/import/jobs", response_model=list[ImportJobResponse])
async def list_organization_imports(
    reader: User = Depends(_import_jobs_reader),
) -> list[ImportJobResponse]:
    """The platform imports of the last day, newest first (#5216): running ones with their progress."""
    from app.services.inventory import import_jobs as jobs

    answers = [ImportJobResponse(**job) for job in await jobs.list_jobs()]
    if not reader.is_admin:
        # #5131: a reader follows the runs; the starting administrator's address stays with administrators.
        answers = [answer.model_copy(update={"started_by_email": None}) for answer in answers]
    return answers


class OrganizationSyncRequest(BaseModel):
    #: A section of the import, or ``all`` for the global schedule that runs every section sync.
    section: Literal["assets", "asset_groups", "software", "primary_assets", "pirs", "all"]
    source: Literal[SourceKey, ""] = ""
    filters: dict[str, Any] = {}
    batch_type: str = ""
    #: A deletion upstream deletes the row here (default since #1134).
    remove_gone: bool = True
    #: The source ids this sync never imports (#1134); omitted: the stored list is kept.
    excluded_external_ids: list[str] | None = None
    #: inbound: the platform is the master; outbound: the XTM One list is (#1134 S3, GET /syncs/directions).
    #: Omitted: the stored direction is kept (inbound for a new sync), so an edit never resets an outbound sync.
    direction: Literal["inbound", "outbound"] | None = None
    #: ``once`` (#5308): run at save, then listed with no next run; editable to a repeating schedule.
    frequency: Literal["once", "hourly", "daily", "weekly"] = "daily"
    hour: int = 6
    minute: int = 0
    #: 0 Monday ... 6 Sunday (weekly).
    weekday: int = 0
    timezone: str = "UTC"
    enabled: bool = True
    #: Who XTM One acts as in the module of an OpenCTI, OpenAEV or OpenCRQ sync (#2650): required to
    #: create one; omitted on an edit, the stored choice is kept. Ignored for any other source.
    run_as_user_id: str | None = None


class OrganizationSyncResponse(BaseModel):
    id: str
    section: str
    source: str
    filters: dict[str, Any]
    batch_type: str
    remove_gone: bool
    excluded_external_ids: list[str] = []
    direction: str = "inbound"
    #: Outbound: how many platform rows this sync created and keeps in step.
    outbound_count: int = 0
    frequency: str
    hour: int
    minute: int
    weekday: int
    timezone: str
    enabled: bool
    #: Why the sync stopped by itself (a missing or revoked token); empty while it runs.
    paused_reason: str
    owner_email: str | None = None
    #: "Runs as" of the sync (#2650): the user it reads as, None when nobody is chosen.
    run_as_user_id: str | None = None
    run_as_name: str | None = None
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    #: ``{added, updated, removed, version, error}`` of the last run.
    last_result: dict[str, Any] | None = None
    #: #5131: when the run in progress started (ISO), ``""`` when its start is unknown, ``None`` when none runs.
    running_since: str | None = None
    #: #5131: the sync waits for the scheduler's next tick (Run now, Run all syncs, or behind another asset writer).
    queued: bool = False


def _run_as_name(owner: Any, *, admin: bool) -> str | None:
    """The sync owner's display name; the email fallback is for administrators only (#5131)."""
    if owner is None:
        return None
    name = getattr(owner, "full_name", None)
    if name:
        return str(name)
    return owner.email if admin else None


async def _sync_response(db: AsyncSession, row: Any, *, admin: bool = True) -> OrganizationSyncResponse:
    from app.services.inventory import sync as osync

    owner = await db.get(User, row.owner_user_id) if row.owner_user_id else None
    running = await osync.running_since(row.id)
    return OrganizationSyncResponse(
        running_since=running,
        queued=osync.is_queued(row, running=running is not None),
        id=str(row.id),
        section=row.section,
        source=row.source,
        filters=row.filters or {},
        batch_type=row.batch_type,
        remove_gone=row.remove_gone,
        excluded_external_ids=list(row.excluded_external_ids or []),
        direction=getattr(row, "direction", None) or "inbound",
        outbound_count=len(getattr(row, "outbound_ids", None) or {}),
        frequency=row.frequency,
        hour=row.hour,
        minute=row.minute,
        weekday=row.weekday,
        timezone=row.timezone,
        enabled=row.enabled,
        paused_reason=row.paused_reason,
        # #5131: a reader follows the syncs; the saving administrator's address stays with administrators,
        # so a reader's run_as_name is the owner's name alone, never the address it falls back to.
        owner_email=owner.email if owner and admin else None,
        run_as_user_id=str(owner.id) if owner else None,
        run_as_name=_run_as_name(owner, admin=admin),
        next_run_at=row.next_run_at,
        last_run_at=row.last_run_at,
        last_result=row.last_result,
    )


async def _apply_sync_body(db: AsyncSession, row: Any, body: OrganizationSyncRequest, admin: User) -> None:
    """Write *body* on *row*, refused with 422 when the scheduler could not run it.

    A sync of a module (OpenCTI, OpenAEV, OpenCRQ) reads as the user chosen in its
    "Act in <module> as" dialog (#2650): required on create, kept on an edit that
    names nobody, never the saving administrator by default. Any other source reads
    as the administrator who saved it, as before.
    """
    from app.services import module_run_as
    from app.services.inventory import sync as osync

    fields = body.model_dump(exclude={"run_as_user_id"})
    owner_id = admin.id
    if module_run_as.is_module(body.source):
        stored = getattr(row, "owner_user_id", None)
        if body.run_as_user_id is None and stored is not None and getattr(row, "source", None) == body.source:
            owner_id = stored
        else:
            try:
                owner_id = await module_run_as.resolve(
                    db, actor=admin, raw=body.run_as_user_id, providers=[body.source]
                )
            except module_run_as.RunAsRefusedError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    try:
        # Saving again is how a paused sync resumes.
        osync.define(row, owner_id=owner_id, **fields)
    except osync.SyncRefusedError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


class SyncDirectionSupport(BaseModel):
    section: str
    source: str
    directions: list[str]
    #: Why outbound is not offered (empty when it is).
    reason: str = ""


@router.get("/syncs/directions", response_model=list[SyncDirectionSupport])
async def list_organization_sync_directions(
    admin: User = Depends(require_admin),
) -> list[SyncDirectionSupport]:
    """Per section and platform, the directions a sync may take and why outbound is not offered (#1134 S3)."""
    from app.services.inventory import outbound
    from app.services.inventory import platform_import as imp

    return [
        SyncDirectionSupport(
            section=section,
            source=source,
            directions=list(outbound.directions(section, source)[0]),
            reason=outbound.directions(section, source)[1],
        )
        for section, sources in imp.SECTION_SOURCES.items()
        for source in sources
    ]


async def require_sync_reader(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> User:
    """Who reads the sources and syncs (#5131): administrators, and in XTM One every person with a CTEM right.

    CTEM > Inventory > Configuration is read-only for them, never hidden; every write stays administrators only.
    """
    if user.is_admin:
        return user
    from app.core.config import settings
    from app.services.ctem.core import access as ctem_access

    if not settings.is_copilot_like and await ctem_access.level(db, user) is not None:
        return user
    raise HTTPException(status_code=403, detail="Administrator access required")


@router.get("/syncs", response_model=list[OrganizationSyncResponse])
async def list_organization_syncs(
    scope: Literal["profile", "inventory", ""] = "",
    db: AsyncSession = Depends(get_db),
    reader: User = Depends(require_sync_reader),
) -> list[OrganizationSyncResponse]:
    """The scheduled syncs, global first (#11913); *scope* keeps one location's sections (#1134 S2)."""
    from app.services.inventory import sync as osync

    return [await _sync_response(db, row, admin=reader.is_admin) for row in await osync.all_syncs(db, scope)]


@router.post("/syncs", response_model=OrganizationSyncResponse, status_code=201)
async def create_organization_sync(
    body: OrganizationSyncRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationSyncResponse:
    """Keep one section in sync with one platform on a schedule, or schedule them all (#11913)."""
    from app.models.organization_profile import OrganizationContextSync
    from app.services.audit import log_audit
    from app.services.inventory import sync as osync

    if body.section == osync.ALL_SECTIONS and await osync.global_sync_exists(db):
        raise HTTPException(status_code=409, detail="A Sync all schedule exists already: edit it.")
    row = OrganizationContextSync()
    await _apply_sync_body(db, row, body, admin)
    db.add(row)
    await db.flush()
    await log_audit(
        db,
        user=admin,
        action="create",
        entity_type="organization_context_sync",
        entity_id=row.id,
        entity_name=f"{row.section} from {row.source or 'every source'}",
        summary=f"Organization sync of {row.section} scheduled {row.frequency}",
        details=body.model_dump(),
    )
    await db.commit()
    return await _sync_response(db, row)


async def _sync_or_404(db: AsyncSession, sync_id: uuid.UUID) -> Any:
    from app.models.organization_profile import OrganizationContextSync

    row = await db.get(OrganizationContextSync, sync_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Sync not found")
    return row


@router.put("/syncs/{sync_id}", response_model=OrganizationSyncResponse)
async def update_organization_sync(
    sync_id: uuid.UUID,
    body: OrganizationSyncRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationSyncResponse:
    """Change a sync; saving it again also resumes a paused one with this administrator's token (#11913)."""
    from app.services.audit import log_audit

    row = await _sync_or_404(db, sync_id)
    if (row.section == "all") != (body.section == "all"):
        raise HTTPException(status_code=422, detail="A section sync cannot become Sync all, nor the reverse.")
    await _apply_sync_body(db, row, body, admin)
    await log_audit(
        db,
        user=admin,
        action="update",
        entity_type="organization_context_sync",
        entity_id=row.id,
        entity_name=f"{row.section} from {row.source or 'every source'}",
        summary=f"Organization sync of {row.section} changed ({'enabled' if row.enabled else 'disabled'})",
        details=body.model_dump(),
    )
    await db.commit()
    return await _sync_response(db, row)


@router.delete("/syncs/{sync_id}", status_code=204)
async def delete_organization_sync(
    sync_id: uuid.UUID,
    rows: Literal["leave", "purge"] = "leave",
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> None:
    """Stop and remove a sync (#11913); *rows* says what becomes of the rows it wrote (#1276).

    ``purge`` removes only the rows this sync wrote, never a row a person or another source wrote. There is
    no ``release`` any more (#5308): a synced row never turns into a row entered by hand.

    ``leave`` (the default) on an inbound sync of a platform never leaves rows no sync owns (#5395): a
    repeating sync stops and stays listed with the schedule Once, its rows, filters and stamp kept, so the
    source stays editable (Edit, Run now, Delete); a Once sync is deleted with its rows only (422 for
    ``leave``). Any other sync (outbound, the global schedule) is removed, its rows kept as they are.
    """
    from app.services.audit import log_audit
    from app.services.inventory import sync as osync

    row = await _sync_or_404(db, sync_id)
    owns_rows = row.direction == "inbound" and bool(row.source) and row.section in osync.SYNCABLE_SECTIONS
    if rows == "leave" and owns_rows:
        if row.frequency == osync.ONCE:
            raise HTTPException(
                status_code=422,
                detail="A sync that runs once is deleted with its rows (rows=purge): kept, its rows would have no sync.",
            )
        row.frequency = osync.ONCE
        row.next_run_at = None
        await log_audit(
            db,
            user=admin,
            action="update",
            entity_type="organization_context_sync",
            entity_id=row.id,
            entity_name=f"{row.section} from {row.source}",
            summary=f"Organization sync of {row.section} stopped, kept as Once with its rows"[:500],
            details={"rows": rows, "frequency": osync.ONCE},
        )
        await db.commit()
        return
    plan_summary: dict[str, Any] | None = None
    if rows != "leave" and row.source:
        plan_summary = await _save_rows_plan(db, admin, source=row.source, mode=rows, sync=row)
    await log_audit(
        db,
        user=admin,
        action="delete",
        entity_type="organization_context_sync",
        entity_id=row.id,
        entity_name=f"{row.section} from {row.source or 'every source'}",
        summary=f"Organization sync of {row.section} deleted, its rows {_ROWS_VERB[rows]}"[:500],
        details={"rows": rows, **(plan_summary or {})},
    )
    section, source = row.section, row.source
    await db.delete(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Another save came in at the same time. Delete it again.") from None
    if owns_rows:
        # #5919: the last import of the deleted sync would draw its row back in the table (its import of the last day).
        from app.services.inventory import import_jobs

        await import_jobs.forget(section, source)


#: How the audit summary names what became of a deleted sync's rows.
_ROWS_VERB = {"leave": "kept", "purge": "purged"}


#: The purged profile fields the asset records hold (#1543), with the records' section: purged in the records.
_RECORD_SECTIONS: dict[str, str] = {"assets_exposure": "assets", "asset_groups": "asset_groups"}


async def _record_refs(db: AsyncSession, *, source: str, sync: Any = None) -> dict[str, list[tuple[str, str]]]:
    """Per record-backed field, the ``(source, external_id)`` the purge removes, read in the records (#5395).

    Empty while the records are not imported yet (the profile JSON still holds the lists).
    """
    from app.services.inventory import asset_records as records
    from app.services.inventory import sources as osources
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None or not await records.is_imported(db, primary.id):
        return {}
    fields = osources.sync_fields(sync.section) if sync is not None else tuple(osources.SOURCED_FIELDS)
    out: dict[str, list[tuple[str, str]]] = {}
    for attr, section in _RECORD_SECTIONS.items():
        if attr not in fields:
            continue
        refs = await records.purge_refs(
            db, primary.id, section, osources.source_key(source), sync_id=str(sync.id) if sync is not None else ""
        )
        if refs:
            out[attr] = refs
    return out


def _with_record_counts(plan: dict[str, Any], refs: dict[str, list[tuple[str, str]]] | None) -> dict[str, Any]:
    """The plan's counts with the record-backed fields counted in the records, past the profile's 5,000 cap."""
    if refs is None:
        return plan
    counts = {k: v for k, v in dict(plan.get("counts") or {}).items() if k not in _RECORD_SECTIONS}
    counts.update({attr: len(found) for attr, found in refs.items()})
    return {**plan, "counts": counts, "count": sum(counts.values())}


async def _save_rows_plan(
    db: AsyncSession, admin: User, *, source: str, mode: str, sync: Any = None
) -> dict[str, Any] | None:
    """Purge a source's rows (one sync's when *sync* is given); the caller commits.

    #5395: the asset and group rows are deleted in the records themselves. A plan on the profile (capped at
    5,000 assets) saved through ``save_version`` removed nothing past the cap, and nothing at all once the
    stored JSON no longer held the lists: a purge answered and the rows stayed. The other fields (primary
    assets) are purged as a new version, planned on the profile read after the records purge.
    """
    from app.services.inventory import asset_records as records
    from app.services.inventory import sources as osources

    if osources.source_key(source) == osources.HAND_KEY:
        raise HTTPException(status_code=422, detail="rows entered by hand are never purged; remove them in their table")
    refs = await _record_refs(db, source=source, sync=sync)
    removed: dict[str, int] = {}
    from app.services.organizations import get_primary

    # _record_refs answers rows only for an imported primary organization.
    primary = await get_primary(db) if refs else None
    if primary is not None:
        for attr, found in refs.items():
            gone = await records.remove_rows(
                db, primary.id, _RECORD_SECTIONS[attr], found, origin="import", actor=f"purge:{admin.id}"[:120]
            )
            removed[attr] = len(gone)
        # A purge never answers with rows of its source left (#5395, ctem.one 14 Dec 2026: 416 rows announced,
        # the dialog closed, the row stayed): anything the records still hold fails it, nothing saved.
        left = await _record_refs(db, source=source, sync=sync)
        short = {attr: len(found) for attr, found in left.items() if found}
        if short:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"The purge left {sum(short.values())} of {sum(len(f) for f in refs.values())} rows of "
                    f"{osources.display_name(osources.source_key(source))}; nothing was removed. Purge again."
                ),
            )
    # The asset lists come from the records (#1543): a plan on the stored JSON would re-save stale lists.
    _current, base = await org_context.current_profile(db)
    fields = osources.sync_fields(sync.section) if sync is not None else tuple(osources.SOURCED_FIELDS)
    if refs or removed or await _records_imported(db):
        fields = tuple(f for f in fields if f not in _RECORD_SECTIONS)
    try:
        plan = osources.plan_rows(
            base,
            source=source,
            mode=mode,
            sync_id=str(sync.id) if sync is not None else "",
            fields=fields,
        )
    except osources.SourceRefusedError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    summary = plan.as_dict()
    if removed:
        counts = {**summary["counts"], **removed}
        summary = {**summary, "counts": counts, "count": sum(counts.values())}
    if not plan.count or plan.profile is None:
        return summary
    label = f"sync {sync.section} from {osources.display_name(osources.source_key(source))}" if sync is not None else ""
    sources = {
        attr: {"source": plan.source, "basis": osources.plan_basis(plan, who=admin.email, sync_label=label)}
        for attr in plan.touched
    }
    saved = await org_context.save_version(db, plan.profile, source="import", author_user_id=admin.id, sources=sources)
    return {**summary, "version": saved.version}


async def _records_imported(db: AsyncSession) -> bool:
    """Whether the primary organization's asset rows live in the records (#1543)."""
    from app.services.inventory import asset_records as records
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    return primary is not None and await records.is_imported(db, primary.id)


class RowsPlanResponse(BaseModel):
    source: str
    mode: str
    count: int
    #: Profile field -> rows touched.
    counts: dict[str, int]
    #: Profile field -> the first names touched.
    rows: dict[str, list[str]]
    #: Profile field -> rows of other sources with the same name, kept as they are.
    kept_elsewhere: dict[str, list[str]]
    version: int | None = None


@router.get("/syncs/{sync_id}/rows-preview", response_model=RowsPlanResponse)
async def preview_organization_sync_rows(
    sync_id: uuid.UUID,
    mode: Literal["purge"] = "purge",
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> RowsPlanResponse:
    """What deleting a sync with *mode* would do to the rows it wrote; nothing saved (#1276)."""
    from app.services.inventory import sources as osources

    row = await _sync_or_404(db, sync_id)
    _current, base = await org_context.current_profile(db)
    if not row.source:
        return RowsPlanResponse(source="", mode=mode, count=0, counts={}, rows={}, kept_elsewhere={})
    plan = osources.plan_rows(
        base, source=row.source, mode=mode, sync_id=str(row.id), fields=osources.sync_fields(row.section)
    )
    refs = await _record_refs(db, source=row.source, sync=row) if await _records_imported(db) else None
    return RowsPlanResponse(**_with_record_counts(plan.as_dict(), refs))


class SyncHistoryEntry(BaseModel):
    at: datetime
    action: str
    by: str | None = None
    summary: str
    trigger: str = ""
    added: int | None = None
    updated: int | None = None
    removed: int | None = None
    #: #6723: the assets the run kept and newly marked as no longer returned by the source.
    missing: int | None = None
    version: int | None = None
    error: str | None = None


@router.get("/syncs/{sync_id}/history", response_model=list[SyncHistoryEntry])
async def organization_sync_history(
    sync_id: uuid.UUID,
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _reader: User = Depends(require_sync_reader),
) -> list[SyncHistoryEntry]:
    """The last runs of a sync that changed the profile or failed, and its saves, newest first (#1276)."""
    from app.services.inventory import sources as osources

    await _sync_or_404(db, sync_id)
    return [SyncHistoryEntry(**entry) for entry in await osources.sync_history(db, sync_id, limit=limit)]


class OrganizationSourceResponse(BaseModel):
    key: str
    display_name: str
    #: Profile field -> rows of this source.
    rows: dict[str, int]
    total: int
    #: The agent that last wrote this source's rows, when a saved version names it.
    written_by_agent: str = ""
    sync_ids: list[str] = []


@router.get("/sources", response_model=list[OrganizationSourceResponse])
async def list_organization_sources(
    scope: Literal["profile", "inventory", ""] = "",
    db: AsyncSession = Depends(get_db),
    _reader: User = Depends(require_sync_reader),
) -> list[OrganizationSourceResponse]:
    """Every source of rows of the profile, with its name, rows per field and syncs (#1276; no kind since #5308)."""
    from app.services.inventory import sources as osources
    from app.services.inventory import sync as osync

    _current, base = await org_context.current_profile(db)
    syncs = await osync.all_syncs(db, scope)
    writers = await osources.writer_agents(db)
    return [
        OrganizationSourceResponse(**summary.as_dict())
        for summary in osources.summarize(base, syncs, scope=scope, writers=writers)
    ]


@router.get("/sources/{source}/rows-preview", response_model=RowsPlanResponse)
async def preview_organization_source_rows(
    source: str,
    mode: Literal["purge"] = "purge",
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> RowsPlanResponse:
    """What purging every row of *source* would do; nothing saved (#1276)."""
    from app.services.inventory import sources as osources

    _current, base = await org_context.current_profile(db)
    try:
        plan = osources.plan_rows(base, source=source, mode=mode)
    except osources.SourceRefusedError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    refs = await _record_refs(db, source=source) if await _records_imported(db) else None
    return RowsPlanResponse(**_with_record_counts(plan.as_dict(), refs))


class SourceRowsRequest(BaseModel):
    mode: Literal["purge"] = "purge"


@router.post("/sources/{source}/rows", response_model=RowsPlanResponse)
async def apply_organization_source_rows(
    source: str,
    body: SourceRowsRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> RowsPlanResponse:
    """Purge every row *source* wrote (an agent, a partner, a CSV import), as a new version (#1276)."""
    from app.services.audit import log_audit

    outcome = await _save_rows_plan(db, admin, source=source, mode=body.mode) or {}
    # A records-only purge saves no version (#5395): it is audited all the same.
    if outcome.get("version") is not None or outcome.get("count"):
        await log_audit(
            db,
            user=admin,
            action="delete",
            entity_type="organization_context",
            entity_name=source[:200],
            summary=f"Organization rows of {source} {_ROWS_VERB[body.mode]}: {outcome.get('count', 0)}"[:500],
            details=outcome,
        )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Another save came in at the same time. Try again.") from None
    return RowsPlanResponse(**outcome)


@router.post("/syncs/{sync_id}/run", response_model=OrganizationSyncResponse)
async def run_organization_sync(
    sync_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationSyncResponse:
    """Queue a sync to run now, outside its schedule (#11913; #5131: queued, never run in the request).

    The scheduler's next tick runs it, one sync after the other, so Run all syncs never makes two runs write
    the assets at once; a sync that meets another writer of the organization's assets waits behind it, queued.
    The answer carries ``queued`` (or ``running_since`` when a run of it is already in progress); the page
    follows the row until its run ends. A disabled or paused sync is refused (409).
    """
    from app.services.audit import log_audit
    from app.services.inventory import sync as osync

    row = await _sync_or_404(db, sync_id)
    if not row.enabled or row.paused_reason:
        raise HTTPException(
            status_code=409, detail=row.paused_reason or "The sync is disabled: enable it, then run it."
        )
    if await osync.running_since(row.id) is None:
        queued_at = osync.queue_now(row)
        await log_audit(
            db,
            user=admin,
            action="trigger",
            entity_type="organization_context_sync",
            entity_id=row.id,
            entity_name=f"{row.section} from {row.source or 'every source'}",
            summary=f"Organization sync of {row.section} queued to run now by {admin.email}"[:500],
            details={"queued_at": queued_at.isoformat(), "trigger": f"run now by {admin.email}"},
        )
        await db.commit()
    return await _sync_response(db, row)


# ---------------------------------------------------------------------------
# #5251 S3: every route above is served under its domain's prefix, and only there.
# ---------------------------------------------------------------------------

#: The organization profile: identity, business, risk, PIRs, enterprise knowledge, injection.
ORGANIZATION_PREFIX = "/api/v1/organization"
#: Assets, groups, software, primary assets, owners, sources, syncs, import, changes, OpenCRQ sync.
INVENTORY_PREFIX = "/api/v1/inventory"

#: First path segments of the organization profile's routes ("" is the profile itself).
_ORGANIZATION_SEGMENTS = frozenset({"", "injection", "enterprise-knowledge", "pirs", "intelligence-policy"})
#: First path segments served by a settings domain; every other segment belongs to the inventory.
_DOMAIN_SEGMENTS = {"attack-surface": "/api/v1/signals", "ticketing": "/api/v1/cases"}


def _segment(path: str) -> str:
    return path.lstrip("/").split("/", 1)[0]


def home_prefix(path: str) -> str:
    """The prefix a route of this module is served under, from its path (``/assets/{asset_id}``)."""
    segment = _segment(path)
    if segment in _ORGANIZATION_SEGMENTS:
        return ORGANIZATION_PREFIX
    return _DOMAIN_SEGMENTS.get(segment, INVENTORY_PREFIX)


def routers_by_prefix() -> dict[str, APIRouter]:
    """This module's routes grouped by the prefix they are served under, one router each."""
    homes: dict[str, APIRouter] = {}
    for route in router.routes:
        homes.setdefault(home_prefix(getattr(route, "path", "")), APIRouter()).routes.append(route)
    return homes
