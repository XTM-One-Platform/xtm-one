# SPDX-License-Identifier: Apache-2.0

"""Organization profile API (#8987): read for every signed-in user, save for administrators.

``GET /api/v1/organization-context`` answers the current profile, its
version and the contract fields not filled; ``GET /versions`` lists the
saved versions; ``PUT`` saves a new version (administrators only);
``POST /draft`` proposes a profile from the connected platforms without
saving it; ``POST /ai-draft`` proposes field values with a model from the
inputs the administrator gives (#9484, nothing saved); ``GET /pirs`` lists
the connected OpenCTI's PIRs for the PIR picker (administrators);
``GET /proposals`` and ``POST /proposals/{id}/decide`` review the changes
proposed from chat (#9484, S-a2); ``GET /setup-prompt`` and
``POST /setup-prompt`` carry the first-login setup proposal, shown once per
instance (#9173, S3); ``DELETE /setup-prompt`` forgets its answer so it is
proposed again (Settings > Platform, Reset onboarding). The
rules are ``services/organization_context.py``'s; agents read the same
profile through ``get_organization``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Body, Depends, File, Form, Header, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_admin, require_agentic_ai
from app.models.organization_context import OrganizationContextVersion
from app.models.user import User
from app.services import organization_context as org_context
from app.services.organizations import get_primary as get_primary_organization

router = APIRouter()


class OrganizationContextResponse(BaseModel):
    version: int | None
    source: str | None
    created_at: datetime | None
    author_user_id: str | None
    profile: dict[str, Any]
    missing_fields: list[str]
    #: On a save: list field -> the names of the rows it held in the version before and no longer holds (#1473).
    removed_rows: dict[str, list[str]] = {}
    #: The provenance a version keeps (a restore names the version it restored from, #1473).
    sources: dict[str, Any] | None = None
    #: On a save or a restore: the row fields the request carried and the profile API ignored (#1752):
    #: the asset and group rows are written through their own row API only.
    ignored_row_fields: list[str] = Field(
        default_factory=list,
        description="Row fields the save or restore carried and ignored: rows are written through /assets and /asset-groups.",
    )
    #: How many asset rows and groups the records hold (#1752); ``None`` before their import.
    row_counts: dict[str, int] | None = Field(
        default=None,
        description="Asset rows and groups held, keyed assets_exposure and asset_groups; the rows are read from /assets and /asset-groups.",
    )
    #: #4283: on a save that changed ``attack_surface.stale_after_days``, the dry run of the CTEM re-scope
    #: against the new threshold (stale_asset signals to withdraw, cases to close); nothing is written.
    stale_threshold_rescope: dict[str, Any] | None = Field(
        default=None,
        description="On a save that changed attack_surface.stale_after_days: the dry-run counts of the stale_asset re-scope.",
    )


class OrganizationContextVersionSummary(BaseModel):
    version: int
    source: str
    created_at: datetime
    author_user_id: str | None
    missing_fields: list[str]
    #: The primary assets the version holds (#1558): the restore picker shows which version still has them.
    primary_assets: int = 0
    #: An ``ai_draft`` version's accepted proposals: field -> ``{source, basis}``.
    sources: dict[str, Any] | None = None


class SaveOrganizationContextRequest(BaseModel):
    profile: dict[str, Any]
    source: Literal["form", "draft", "api", "ai_draft"] = "form"
    #: With ``ai_draft``: the accepted proposals' provenance, field -> ``{source, basis}``.
    sources: dict[str, dict[str, str]] | None = None
    #: The version the profile was edited from: another version saved since answers 409, nothing saved (#1473).
    #: Omitted: no check (a client written before it).
    based_on_version: int | None = None


class PatchOrganizationContextRequest(BaseModel):
    #: Top-level profile fields to set (#1738), every other field kept as stored. The asset rows
    #: (``assets_exposure``, ``asset_groups``) are never sent: the row API owns them.
    fields: dict[str, Any]
    #: The version the fields were edited from: another version saved since answers 409, nothing saved.
    based_on_version: int | None = None


class RestoreOrganizationContextRequest(BaseModel):
    #: The profile fields to take from the past version (e.g. ``primary_assets``); empty: every field.
    fields: list[str] = []
    #: The current version the restore starts from: another version saved since answers 409.
    based_on_version: int | None = None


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


class DraftOrganizationContextRequest(BaseModel):
    #: OpenCRQ tenant, when the administrator belongs to several.
    tenant_id: str = ""


class OrganizationPir(BaseModel):
    id: str
    name: str


class OrganizationPirsResponse(BaseModel):
    pirs: list[OrganizationPir]
    #: ``None`` when read; ``not_connected`` or ``unreadable`` otherwise (the page shows the saved names).
    unavailable: Literal["not_connected", "unreadable"] | None = None
    #: The connected OpenCTI's base URL, to link each PIR; empty when not connected.
    opencti_url: str = ""


class DraftOrganizationContextResponse(BaseModel):
    #: The version the draft starts from (``None`` before the first save).
    based_on_version: int | None
    #: The proposed profile: the current one with its empty fields filled.
    profile: dict[str, Any]
    #: One entry per field the draft filled: ``field``, ``source`` platform, ``detail``.
    filled: list[dict[str, str]]
    #: The platforms that could not be read, and why.
    unavailable: list[str]
    missing_fields: list[str]


def _response(
    row: OrganizationContextVersion | None,
    removed_rows: dict[str, list[str]] | None = None,
    *,
    profile: org_context.OrganizationProfile | None = None,
    ignored_row_fields: list[str] | None = None,
    row_counts: dict[str, int] | None = None,
) -> OrganizationContextResponse:
    profile = profile if profile is not None else org_context.parse_profile(row.profile if row else {})
    # #1752 slice 3b: the profile API carries profile fields only. The asset and group rows are read
    # through their own paged APIs (/assets, /asset-groups); the answer names how many there are.
    if row_counts is None:
        row_counts = {name: len(getattr(profile, name)) for name in sorted(_ROW_FIELDS)}
    return OrganizationContextResponse(
        ignored_row_fields=ignored_row_fields or [],
        row_counts=row_counts,
        version=row.version if row else None,
        source=row.source if row else None,
        created_at=row.created_at if row else None,
        author_user_id=str(row.author_user_id) if row and row.author_user_id else None,
        profile=profile.model_dump(mode="json", exclude=set(_ROW_FIELDS)),
        missing_fields=org_context.missing_fields(profile),
        removed_rows=removed_rows or {},
        sources=row.sources if row else None,
    )


async def _write_answer(
    db: AsyncSession,
    row: OrganizationContextVersion,
    removed_rows: dict[str, list[str]],
    ignored: list[str],
) -> OrganizationContextResponse:
    """The answer of a PUT or a restore: the rows read from the records, as GET and PATCH answer them (#1752)."""
    profile = await org_context.hydrated_profile(db, row) if getattr(row, "organization_id", None) else None
    return _response(row, removed_rows, profile=profile, ignored_row_fields=ignored)


async def _with_threshold_rescope(
    answer: OrganizationContextResponse, row: OrganizationContextVersion, before: dict[str, Any] | None
) -> OrganizationContextResponse:
    """#4283 point 3: *answer* with the re-scope dry run a ``stale_after_days`` change calls for."""
    from app.core.config import settings
    from app.services import ctem_stale_signal_rescope as caseless

    change = caseless.threshold_changed(before, getattr(row, "profile", None) or {})
    organization_id = getattr(row, "organization_id", None)
    if change is None or organization_id is None or settings.is_copilot_like:
        return answer
    answer.stale_threshold_rescope = await caseless.threshold_preview(organization_id, change)
    return answer


def _stale_base(based_on_version: int | None, current: OrganizationContextVersion | None) -> None:
    """409 when *based_on_version* is given and another version was saved since (#1473)."""
    if based_on_version is None:
        return
    latest = current.version if current is not None else None
    if latest != based_on_version:
        raise HTTPException(
            status_code=409,
            detail=(
                f"The profile changed since version {based_on_version} "
                f"(now version {latest}). Reload and apply your change again: nothing was saved."
            ),
        )


@router.get("", response_model=OrganizationContextResponse)
async def get_organization_context(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> OrganizationContextResponse:
    """The current profile (empty with every field missing before the first save).

    Profile fields only (#1752): no asset or group row, whatever the inventory
    size; ``row_counts`` names how many there are. The rows are read and written
    through ``/assets`` and ``/asset-groups``, never through a profile version.
    """
    row, profile = await org_context.current_profile(db)
    counts = await org_context.asset_list_counts(db, row.organization_id if row is not None else None)
    # #5043: the name field shows the primary organization's name (created at startup) until one is saved.
    if not profile.name.strip():
        primary = await get_primary_organization(db)
        if primary is not None and primary.name.strip():
            profile = profile.model_copy(update={"name": primary.name})
    return _response(row, profile=profile, row_counts=counts)


class OrganizationContextInjection(BaseModel):
    #: Whether every agent's system prompt starts with the organization summary
    #: (#11533); an agent or an assignment may override it (inherit | always | off).
    enabled: bool
    #: The categories every inheriting agent preloads after the basic block
    #: (none by default); an agent or an assignment may set its own list.
    #: Omitted on a write: unchanged.
    categories: list[str] | None = None
    #: Every category the model has, in order (read-only, for the selector).
    available_categories: list[str] = []


async def _injection(db: AsyncSession) -> OrganizationContextInjection:
    from app.services.organization_context_categories import available_names
    from app.services.organization_context_injection import platform_categories, platform_enabled

    return OrganizationContextInjection(
        enabled=await platform_enabled(db),
        categories=await platform_categories(db),
        # Copilot mode offers none: the profile is its identity alone (#1690).
        available_categories=list(available_names()),
    )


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
    from app.services.organization_context_categories import checked_for_api, normalize_categories

    settings_row = await get_platform_settings(db)
    categories = checked_for_api(body.categories) if body.categories is not None else None
    if categories is not None and categories != normalize_categories(settings_row.organization_context_categories):
        settings_row.organization_context_categories = categories
        await log_audit(
            db,
            user=admin,
            action="configure",
            entity_type="organization_context",
            entity_name="injection",
            summary="Organization context preloaded categories: " + (", ".join(categories) or "none"),
            details={"categories": categories},
        )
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
    from app.services.ctem_attack_surface import SUPPORTED_PROVIDERS

    return AttackSurfaceProviders(providers=list(SUPPORTED_PROVIDERS))


class TicketingSyncOptions(BaseModel):
    #: The target's provider (jira, servicenow), ``None`` when no adapter (``reason`` says why).
    provider: str | None = None
    reason: str | None = None
    #: The cause the card names and acts on: not_connected, not_authorized, no_site, integration_missing, unavailable, unread.
    reason_code: str | None = None
    #: Jira: the create-screen custom fields ``{id: {name, values}}`` (values ``None``: free field); ``None``: not read.
    fields: dict[str, Any] | None = None
    #: Jira: the assignable users matching ``q``, ``[{account_id, name}]``; ``None``: not read.
    users: list[dict[str, str]] | None = None
    #: Jira: the display name of the stored or given assignee, ``None`` when not found.
    assignee_name: str | None = None


@router.get("/ticketing/sync-options", response_model=TicketingSyncOptions)
async def get_ticketing_sync_options(
    integration: str | None = Query(default=None, max_length=100),
    project: str | None = Query(default=None, max_length=200),
    record_type: str | None = Query(default=None, max_length=80),
    assignee: str | None = Query(default=None, max_length=128),
    q: str = Query(default="", max_length=100),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> TicketingSyncOptions:
    """The Jira fields and assignable users the CTEM case sync card offers (#4899, administrators).

    The target is the saved profile's, each query value given replacing its own (the card
    reads the target being edited before it is saved).
    """
    from app.services.ctem_ticketing import sync_field_options

    _row, profile = await org_context.current_profile(db)
    target = profile.ticketing
    sync_update: dict[str, Any] = {}
    if record_type is not None:
        sync_update["record_type"] = record_type
    if assignee is not None:
        sync_update["assignee"] = assignee
    target_update: dict[str, Any] = {"sync": target.sync.model_copy(update=sync_update)}
    if integration is not None:
        target_update["integration"] = integration
    if project is not None:
        target_update["project"] = project
    edited = profile.model_copy(update={"ticketing": target.model_copy(update=target_update)})
    return TicketingSyncOptions(**await sync_field_options(db, edited, q))


@router.get("/versions", response_model=list[OrganizationContextVersionSummary])
async def list_organization_context_versions(
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> list[OrganizationContextVersionSummary]:
    """The saved versions, newest first (administrators)."""
    rows = await org_context.list_versions(db, limit=limit)
    return [
        OrganizationContextVersionSummary(
            version=row.version,
            source=row.source,
            created_at=row.created_at,
            author_user_id=str(row.author_user_id) if row.author_user_id else None,
            missing_fields=org_context.missing_fields(org_context.parse_profile(row.profile)),
            primary_assets=len((row.profile or {}).get("primary_assets") or []),
            sources=row.sources,
        )
        for row in rows
    ]


async def _checked_profile(
    db: AsyncSession,
    admin: User,
    stored: dict[str, Any] | None,
    profile: org_context.OrganizationProfile,
    *,
    links_against: org_context.OrganizationProfile | None = None,
) -> org_context.OrganizationProfile:
    """The checks every hand save runs (form PUT and restore, #1473): 422 on the first problem.

    Links between lists (``check_links``), the #1367 lock on synced rows, the
    ticketing target; then each PIR is stored with its OpenCTI name (#11589).
    *links_against* (#1752) is the profile whose asset rows the links are judged
    on: the records' rows once the profile API no longer writes them.
    """
    from app.services.ctem_ticketing import target_problem
    from app.services.organization_assets_import import check_links
    from app.services.organization_context_draft import name_saved_pirs
    from app.services.organization_context_locks import synced_edit_problems

    problems = check_links(profile if links_against is None else _with_rows(profile, links_against))
    if problems:
        raise HTTPException(status_code=422, detail=problems[0])
    # A synced row is read-only by hand on every surface: only its local fields change (#1367).
    locked = synced_edit_problems(stored, profile.model_dump(mode="json"))
    if locked:
        raise HTTPException(status_code=422, detail=locked[0])
    ticketing_problem = await target_problem(db, profile)
    if ticketing_problem:
        raise HTTPException(status_code=422, detail=ticketing_problem)
    run_as_problem = await _evidence_health_run_as_problem(db, profile, stored)
    if run_as_problem:
        raise HTTPException(status_code=422, detail=run_as_problem)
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
    from app.services import ctem_evidence_health as evidence_health
    from app.services import module_run_as

    settings = profile.evidence_health
    run_as = (settings.run_as_user_id or "").strip()
    if not run_as:
        return None
    before = (stored or {}).get("evidence_health") or {}
    if isinstance(before, dict) and (before.get("run_as_user_id") or "").strip() == run_as and (
        before.get("integration") or ""
    ).strip() == (settings.integration or "").strip():
        return None
    integration = (settings.integration or "").strip()
    if not integration:
        _state, integration = evidence_health.resolve_pass(
            settings.model_copy(update={"enabled": None}), await evidence_health.connected_integration_ids(db)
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


async def _lock_base(db: AsyncSession, current: OrganizationContextVersion | None) -> dict[str, Any] | None:
    """The profile a hand save is judged against: the one ``GET`` answered (#1738), ``None`` before the first save.

    Once the asset records are imported (#1543) the asset and group rows come
    from the records, where a sync writes its fresh values (``last_seen``):
    judging the submitted rows against the stored version JSON refused a save
    that never touched them.
    """
    if current is None:
        return None
    if getattr(current, "organization_id", None) is None:
        return org_context.parse_profile(current.profile).model_dump(mode="json")
    return (await org_context.hydrated_profile(db, current)).model_dump(mode="json")


#: The fields a ``PATCH`` never sets: the asset and group rows have their own API since #1543.
_ROW_FIELDS: frozenset[str] = frozenset({"assets_exposure", "asset_groups"})
#: The row fields a ``PUT`` or a restore ignores once the records own the rows (#1752).
_IGNORED_ROW_FIELDS: tuple[str, ...] = ("assets_exposure", "asset_groups")


def _with_rows(
    profile: org_context.OrganizationProfile, rows_from: org_context.OrganizationProfile
) -> org_context.OrganizationProfile:
    """*profile* with the asset and group rows of *rows_from*."""
    return profile.model_copy(
        update={"assets_exposure": rows_from.assets_exposure, "asset_groups": rows_from.asset_groups}
    )


async def _rows_owned_by_records(db: AsyncSession, current: OrganizationContextVersion | None) -> bool:
    """Whether the asset records own the rows (#1543): then a profile save never writes them (#1752)."""
    from app.services import organization_asset_records as records

    organization_id = getattr(current, "organization_id", None) if current is not None else None
    return organization_id is not None and await records.is_imported(db, organization_id)


def _stored_rows(submitted: dict[str, Any], stored: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """*submitted* with the row fields of *stored* in place of its own; ``(profile, the row fields it carried)``.

    The stored version's lists go back unchanged, so ``save_version`` sees no
    list change and never rewrites a record: a sync running during the save
    cannot turn it into a conflict or a lock refusal (#1752).
    """
    ignored = [name for name in _IGNORED_ROW_FIELDS if name in submitted]
    kept = {k: v for k, v in submitted.items() if k not in _IGNORED_ROW_FIELDS}
    for name in _ROW_FIELDS:
        if name in stored:
            kept[name] = stored[name]
    return kept, ignored


async def _rebind_ticketing(db: AsyncSession, before: Any, profile: Any) -> None:
    """Rebind the fleets' Ticketing capability when the ticketing targets change (#5153); the caller commits."""
    from app.services.ctem_ticketing_targets import rebind_ticketing_capability

    after = profile.ticketing.model_dump(mode="json")
    # The stored version may predate the ticketing section: read it through the model so a
    # missing section equals the default one and a save that leaves it alone rebinds nothing.
    if org_context.parse_profile(before or {}).ticketing.model_dump(mode="json") == after:
        return
    await rebind_ticketing_capability(db, profile.ticketing)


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
    """Save the next version with *body.fields* set, every other field as stored (administrators, #1738).

    A settings card that edits the owned domains, the outside lens or the
    policy sends its fields alone: no asset row travels, so a synced row a
    sync moved since the last version never blocks it. 422 names an unknown
    field, a row field or a bad value; 409 a stale ``based_on_version``.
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
    _stale_base(body.based_on_version, current)
    stored = org_context.parse_profile(current.profile if current else {}).model_dump(mode="json")
    try:
        profile = org_context.parse_profile({**stored, **body.fields})
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    # The asset lists are the stored ones, unchanged: the lock judges the patched sections only.
    profile = await _checked_profile(db, admin, stored if current is not None else None, profile)
    try:
        row = await org_context.save_version(db, profile, source="form", author_user_id=admin.id)
        await _audit_default_owner(db, admin, stored, profile)
        await _rebind_ticketing(db, stored, profile)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another version was saved at the same time. Reload and save again."
        ) from None
    await db.refresh(row)
    answer = _response(
        row,
        org_context.removed_rows(stored, profile.model_dump(mode="json")),
        profile=await org_context.hydrated_profile(db, row) if getattr(row, "organization_id", None) else None,
    )
    return await _with_threshold_rescope(answer, row, stored if current is not None else None)


@router.put("", response_model=OrganizationContextResponse)
async def save_organization_context(
    body: SaveOrganizationContextRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationContextResponse:
    """Save *body.profile* as the next version (administrators); 422 names the bad field."""
    submitted = dict(body.profile or {})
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
    if kept:
        current = await org_context.current_version(db)
        for key in kept:
            if current is not None and (current.profile or {}).get(key):
                submitted[key] = current.profile[key]
    current = await org_context.current_version(db)
    _stale_base(body.based_on_version, current)
    ignored: list[str] = []
    rows_from: org_context.OrganizationProfile | None = None
    stored: dict[str, Any] | None
    if await _rows_owned_by_records(db, current):
        # #1752: the rows are the row API's alone. The request's row lists are ignored and the stored
        # ones kept, so the save never rewrites a record and a sync running meanwhile never refuses it.
        stored = org_context.parse_profile(current.profile if current else {}).model_dump(mode="json")
        submitted, ignored = _stored_rows(submitted, stored)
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
    try:
        row = await org_context.save_version(
            db,
            profile,
            source=body.source,
            author_user_id=admin.id,
            sources=org_context.accepted_sources(body.sources) if body.source == "ai_draft" else None,
        )
        await _audit_default_owner(db, admin, current.profile if current is not None else None, profile)
        await _rebind_ticketing(db, current.profile if current is not None else None, profile)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another version was saved at the same time. Reload and save again."
        ) from None
    await db.refresh(row)
    answer = await _write_answer(db, row, org_context.removed_rows(stored, profile.model_dump(mode="json")), ignored)
    return await _with_threshold_rescope(answer, row, current.profile if current is not None else None)


@router.get("/versions/{version}", response_model=OrganizationContextResponse)
async def get_organization_context_version(
    version: int,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> OrganizationContextResponse:
    """One saved version's full profile (administrators, #1473); 404 when it does not exist."""
    row = await org_context.get_version(db, version)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Version {version} of the organization profile does not exist.")
    return _response(row)


@router.post("/versions/{version}/restore", response_model=OrganizationContextResponse)
async def restore_organization_context_version(
    version: int,
    body: RestoreOrganizationContextRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationContextResponse:
    """Save the next version with *body.fields* taken from version *version* (administrators, #1473).

    The current profile keeps every other field; the saved version's
    provenance names each restored field ``restored from v<version>``. 404
    for an unknown version, 422 for an unknown field, 409 when
    ``based_on_version`` is not the current version.
    """
    past = await org_context.get_version(db, version)
    if past is None:
        raise HTTPException(status_code=404, detail=f"Version {version} of the organization profile does not exist.")
    current = await org_context.current_version(db)
    _stale_base(body.based_on_version, current)
    owned = await _rows_owned_by_records(db, current)
    if owned:
        # #1752: a restore brings back profile fields only; the rows keep their own history.
        stored = org_context.parse_profile(current.profile if current else {}).model_dump(mode="json")
    else:
        stored = await _lock_base(db, current) or org_context.parse_profile({}).model_dump(mode="json")
    old = org_context.parse_profile(past.profile).model_dump(mode="json")
    ignored: list[str] = []
    rows_from: org_context.OrganizationProfile | None = None
    try:
        merged, fields = org_context.restored_profile(stored, old, body.fields)
        if owned:
            ignored = [name for name in fields if name in _IGNORED_ROW_FIELDS] if body.fields else []
            fields = [name for name in fields if name not in _IGNORED_ROW_FIELDS]
            merged, _ = _stored_rows(merged, stored)
            if not fields:
                raise ValueError(
                    f"{', '.join(ignored)}: the asset rows keep their own history; restore them from the Inventory"
                )
        profile = org_context.parse_profile(merged)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if owned:
        rows_from = await org_context.hydrated_profile(db, current)
    # A restore is a hand save: the same checks as PUT (links, synced-row lock, ticketing, PIR names).
    profile = await _checked_profile(
        db, admin, stored if current is not None else None, profile, links_against=rows_from
    )
    basis = f"restored from v{version} by an administrator"
    sources = {name: {"source": f"restored from v{version}", "basis": basis} for name in fields}
    try:
        row = await org_context.save_version(db, profile, source="api", author_user_id=admin.id, sources=sources)
        await _rebind_ticketing(db, stored, profile)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another version was saved at the same time. Reload and restore again."
        ) from None
    await db.refresh(row)
    return await _write_answer(db, row, org_context.removed_rows(stored, profile.model_dump(mode="json")), ignored)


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
    from app.services.organization_enterprise_knowledge import linked_knowledge_bases

    row = await org_context.current_version(db)
    profile = org_context.parse_profile(row.profile if row else {})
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
    from app.services import organization_assets_import as assets_import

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
            status_code=409, detail="Another version was saved at the same time. Reload and import again."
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
    from app.services.organization_asset_store import ensure_built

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
    source: list[str] = Query(default_factory=list, max_length=50),
    group: list[str] = Query(default_factory=list, max_length=50),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> CanonicalAssetsPage:
    """The canonical assets (one per real thing, its sources and software count), paginated by name.

    Each filter (repeated for several values) keeps the assets holding one of its values; ``group``
    takes asset group ids and keeps the assets one of whose records is a member (#1556).
    """
    from app.services.organization_asset_store import list_assets

    org = await _built_store(db)
    if org is None:
        return CanonicalAssetsPage(items=[], total=0, offset=offset, limit=limit)
    filters = {
        "category": category,
        "subcategory": subcategory,
        "criticality": criticality,
        "internet_facing": internet_facing,
        "source": source,
        "group": group,
    }
    page = await list_assets(db, org, q=q, offset=offset, limit=limit, filters=filters)
    return CanonicalAssetsPage(**vars(page))


@router.get("/assets/facets")
async def read_asset_facets(
    q: str = Query("", max_length=200),
    category: list[str] = Query(default_factory=list, max_length=50),
    subcategory: list[str] = Query(default_factory=list, max_length=50),
    criticality: list[str] = Query(default_factory=list, max_length=50),
    internet_facing: list[str] = Query(default_factory=list, max_length=50),
    source: list[str] = Query(default_factory=list, max_length=50),
    group: list[str] = Query(default_factory=list, max_length=50),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, list[dict[str, Any]]]:
    """Each value the asset list filters on with its asset count, given the search and the other filters picked."""
    from app.services.organization_asset_store import FILTER_FIELDS, asset_facets

    org = await _built_store(db)
    if org is None:
        return {name: [] for name in (*FILTER_FIELDS, "source", "group")}
    filters = {
        "category": category,
        "subcategory": subcategory,
        "criticality": criticality,
        "internet_facing": internet_facing,
        "source": source,
        "group": group,
    }
    return await asset_facets(db, org, q=q, filters=filters)


@router.get("/assets/identity")
async def read_asset_identity(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """How assets are matched and which source each field shows: the saved settings, the defaults, the effective.

    Saved with the profile (``asset_identity``, administrators, ``PUT /organization-context``).
    """
    from app.services import organization_asset_identity as identity
    from app.services.organization_asset_store import identity_settings
    from app.services.organization_context import current_version

    version = await current_version(db, None)
    profile = (version.profile if version is not None else None) or {}
    key_order, precedence = identity_settings(profile)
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
    from app.services.organization_asset_store import find_assets_by_identifier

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
    from app.services.organization_asset_store import assets_of_software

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
    source: str = Query("", max_length=80),
    origin: list[str] = Query(default_factory=list, max_length=10),
    cpe_state: list[str] = Query(default_factory=list, max_length=10),
    unknown_version: bool | None = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> CanonicalAssetsPage:
    """The organization's software (#1495): per software its type, CPE and its state, version and asset counts."""
    from app.services.organization_software_store import list_software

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
    from app.services.organization_software_store import assets_of_version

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
    from app.services.organization_software_store import CSV_COLUMNS, software_csv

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
    from app.services.organization_software_store import SoftwareError, create_software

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
    from app.services.organization_software_store import SoftwareError, update_software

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
    from app.services.organization_asset_store import rebuild_from_profile
    from app.services.organization_software_store import SoftwareError, delete_software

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
    from app.services.organization_asset_store import rebuild_from_profile
    from app.services.organization_software_store import SoftwareError, attach_software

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
    from app.services.organization_asset_store import rebuild_from_profile
    from app.services.organization_software_store import SoftwareError, detach_software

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
    from app.services.organization_software_store import get_software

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
    from app.services.organization_asset_store import list_decisions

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
    from app.services.organization_asset_store import DecisionError, decision_dict, record_decision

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
    from app.services.organization_asset_store import remove_decision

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
    from app.services.organization_asset_records import RecordNotFoundError, StaleRowError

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


def _actor(admin: User) -> str:
    return f"form:{admin.id}"


@router.post("/assets", status_code=201)
async def create_asset_record(
    body: AssetRecordRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Add one asset by hand (administrators, audited); 422 names the bad field or the missing group."""
    from app.services import organization_asset_records as records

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


@router.post("/assets/records/batch")
async def upsert_asset_records(
    body: AssetRecordBatchRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Create or update up to 10,000 rows by ``(source, external_id)``; only the rows that differ are written."""
    from app.services import organization_asset_records as records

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
    from app.services import organization_asset_records as records

    org = await _write_org(db)
    changes = body.model_dump()
    try:
        record = await records.update_record(
            db, org, record_id, changes, origin="form", actor=_actor(admin), if_match=_if_match(if_match)
        )
    except records.RecordError as exc:
        await db.rollback()
        raise _record_http_error(exc) from None
    out = records.record_out(record)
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
    from app.services import organization_asset_records as records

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
    from app.services import organization_asset_records as records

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
    await db.commit()
    return {"written": len(written), "refused": refused, "records": [records.record_out(r) for r in written]}


@router.post("/assets/bulk-delete")
async def bulk_delete_asset_records(
    body: AssetRecordBulkDeleteRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Delete up to 1,000 asset records in one call (an id of another organization is skipped)."""
    from app.services import organization_asset_records as records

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
    """One asset record with its row version (what ``If-Match`` takes)."""
    from app.services import organization_asset_records as records

    org = await _built_store(db)
    if org is None:
        raise HTTPException(status_code=404, detail="No asset record with this id")
    try:
        return records.record_out(await records.get_record(db, org, record_id))
    except records.RecordError as exc:
        raise _record_http_error(exc) from None


@router.get("/asset-groups")
async def list_asset_groups(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Every asset group with its id, row version and asset count (what the row APIs take)."""
    from app.services import organization_asset_records as records

    org = await _built_store(db)
    return {"items": await records.groups_out(db, org) if org is not None else []}


@router.post("/asset-groups", status_code=201)
async def create_asset_group(
    body: AssetGroupRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Add an asset group (administrators, audited); the records that name it join it."""
    from app.services import organization_asset_records as records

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
    from app.services import organization_asset_records as records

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
    from app.services import organization_asset_records as records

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
    from app.services import organization_asset_records as records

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
    from app.services import organization_asset_records as records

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


async def _findings_reader(db: AsyncSession, user: User) -> None:
    """#5204: the findings of an asset are CTEM data: XTM One mode and a CTEM read right, as the findings API reads."""
    from app.api.v1.exposure_findings import require_ctem_reader

    await require_ctem_reader(db=db, user=user)


@router.get("/assets/{asset_id}/findings")
async def list_asset_findings(
    asset_id: uuid.UUID,
    state: list[Literal["open", "fixed"]] = Query(default=[]),
    q: str = Query(default="", max_length=100),
    sort: FindingSort | None = Query(default=None),
    order: Literal["asc", "desc"] = Query(default="asc"),
    limit: int = Query(default=25, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One page of the exposure findings on one inventory asset (#5204): open first, newest sighting first.

    ``state`` narrows the page and its ``total``; ``counts`` (open, fixed) stay those of the whole asset.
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
        db, org, asset_id, states=state, q=q, sort=sort or "", order=order, limit=limit, offset=offset
    )


@router.get("/asset-groups/{group_id}/findings")
async def list_asset_group_findings(
    group_id: uuid.UUID,
    state: list[Literal["open", "fixed"]] = Query(default=[]),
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
    from app.services import organization_asset_records as records
    from app.services.organization_asset_store import assets_in_groups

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
    from app.services import organization_asset_records as records

    org = await _built_store(db)
    if org is None:
        return {"items": {}}
    counts = await records.primary_asset_link_counts(db, org)
    return {
        "items": {
            key: {"total": sum(by_source.values()), **{s: by_source.get(s, 0) for s in ("manual", "opencrq", "rule")}}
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
    from app.services.ctem_primary_assets import SUPPORTERS_SORTS, primary_asset_supporters

    if sort not in SUPPORTERS_SORTS:
        raise HTTPException(status_code=422, detail=f"sort must be one of {', '.join(SUPPORTERS_SORTS)}")

    current = await org_context.current_version(db)
    wanted = " ".join(primary_asset.split()).casefold()
    entry = next(
        (
            dict(j)
            for j in ((current.profile or {}) if current else {}).get("primary_assets") or []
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
    from app.services import organization_asset_records as records

    org = await _write_org(db)
    current = await org_context.current_version(db)
    pa_rows = {
        str(j.get("name") or "").strip().lower()
        for j in ((current.profile or {}) if current else {}).get("primary_assets") or []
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
    from app.services import organization_asset_records as records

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
    from app.services import organization_asset_records as records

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
    from app.services.organization_asset_store import SbomImportError, import_sbom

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
    from app.services import organization_asset_owners as owners

    org = await _built_store(db)
    if org is None:
        return {"items": {}}
    found = await owners.effective_owners(db, org, asset_ids)
    return {"items": await owners.labelled_owners(db, found)}


@router.get("/asset-groups/{group_id}/owner")
async def asset_group_owner(
    group_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The owner set on one asset group (#5152), with its name; ``owner`` is ``null`` when none is set.

    Every inventory reader reads it, administrator or not.
    """
    from app.services import organization_asset_owners as owners

    org = await _built_store(db)
    if org is None:
        return {"owner": None}
    return {"owner": await owners.group_owner(db, org, group_id)}


@router.get("/assets/owners/unresolved")
async def unresolved_asset_owners(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """The suggested owner texts no user or group matched, for an administrator to map (#5150)."""
    from app.services import organization_asset_owners as owners

    org = await _built_store(db)
    return {"items": await owners.unresolved_owners(db, org) if org is not None else []}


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
    from app.services import organization_asset_owners as owners
    from app.services.audit import log_audit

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
    """
    from app.services.ctem_crypto_store import components_for_asset
    from app.services.organization_asset_links import has_source, module_bases, opencrq_tenant, with_record_urls
    from app.services.organization_asset_store import get_asset

    org = await _built_store(db)
    found = (
        await get_asset(
            db,
            org,
            asset_id,
            software_offset=software_offset,
            software_limit=software_limit,
            software_q=software_q,
        )
        if org is not None
        else None
    )
    if found is None or org is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    found["crypto"] = await components_for_asset(db, org, found.get("name"), found.get("records") or [])
    records = found.get("records") or []
    bases = await module_bases(db)
    if "opencrq" in bases and has_source(records, "opencrq"):
        bases["opencrq_tenant"] = await opencrq_tenant(db, str(_user.id))
    found["records"] = with_record_urls(records, bases)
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
    from app.services.organization_context_opencrq import run_sync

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
            status_code=409, detail="Another version was saved at the same time. Run the sync again."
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
    from app.services.organization_context_draft import backfill_pir_names, list_pirs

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


class IntelligencePolicyResponse(BaseModel):
    pirs: list[IntelligencePolicyPir]
    total: int
    #: Set by a refresh: the OpenCTIs it could not read (their rows are kept as they were).
    errors: list[IntelligencePolicyReadError] = Field(default_factory=list)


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
    from app.services.organization_pirs import list_rows

    rows = await list_rows(db)
    needle = search.strip().casefold()
    if needle:
        rows = [r for r in rows if needle in f"{r.name} {r.pir_id} {r.owner} {r.question}".casefold()]
    offset, limit = max(offset, 0), min(max(limit, 1), 200)
    return IntelligencePolicyResponse(pirs=[_policy_pir(r) for r in rows[offset : offset + limit]], total=len(rows))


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
    from app.services.organization_pirs import PirPolicyError, apply_edit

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
    from app.services.organization_pirs import list_rows, refresh_all

    result = await refresh_all(db, acting_user_id=admin.id)
    await db.commit()
    rows = await list_rows(db)
    errors = [
        IntelligencePolicyReadError(
            integration_id=integration_id,
            integration=result.get("names", {}).get(integration_id, "OpenCTI"),
            reason=reason,
        )
        for integration_id, reason in result.get("errors", {}).items()
    ]
    return IntelligencePolicyResponse(pirs=[_policy_pir(r) for r in rows[:25]], total=len(rows), errors=errors)


class AiDraftProposal(BaseModel):
    field: str
    value: Any
    source: str
    confidence: Literal["high", "medium", "low"]
    basis: str
    #: An inferred amount: shown "Check this", never pre-accepted.
    check: bool
    #: The current value; equal to ``value`` for an unchanged field (shown under "Unchanged (n)", never offered).
    current: Any
    #: The current version already holds a different value: never pre-accepted.
    conflict: bool


class AiDraftOrganizationContextResponse(BaseModel):
    based_on_version: int | None
    proposals: list[AiDraftProposal]
    #: Contract fields the profile misses and no input supports (never guessed).
    not_supported: list[str]
    #: PIRs the model suggests creating: suggestions only, never created.
    suggested_pirs: list[str]
    unavailable: list[str]
    notes: list[str]
    usage: dict[str, int]


@router.post("/ai-draft", response_model=AiDraftOrganizationContextResponse)
async def ai_draft_organization_context(
    description: str = Form(default=""),
    website: str = Form(default=""),
    use_platforms: bool = Form(default=True),
    tenant_id: str = Form(default=""),
    documents: list[UploadFile] | None = File(default=None),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
    # A model call on the administrator's click: refused when AI is off or unlicensed.
    _gate: None = Depends(require_agentic_ai),
) -> AiDraftOrganizationContextResponse:
    """Per-field proposals from a model over the inputs given (administrators); nothing is saved.

    One metered agentic request on the administrator's quota, refused (429)
    before anything is read. Documents are read in memory for this request
    only; the website is fetched only when given. 422 names a bad input or an
    unusable model answer. Save the accepted fields with ``PUT`` and source
    ``ai_draft``.
    """
    from app.services import organization_context_ai_draft as ai
    from app.services.agent_chat import enforce_agentic_quota
    from app.services.agentic_executions import SOURCE_ORGANIZATION_AI_DRAFT

    documents = documents or []
    if len(documents) > ai.MAX_DOCUMENTS:
        raise HTTPException(status_code=422, detail=f"At most {ai.MAX_DOCUMENTS} documents can be read by one draft.")
    held: list[ai.DraftDocument] = []
    for upload in documents:
        content = await upload.read(ai.DOCUMENT_MAX_BYTES + 1)
        held.append(ai.DraftDocument(name=(upload.filename or "document")[:200], content=content))
    inputs = ai.AiDraftInputs(
        description=description, documents=held, website=website, use_platforms=use_platforms, tenant_id=tenant_id
    )
    try:
        inputs.validate()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    refusal = await enforce_agentic_quota(db, str(admin.id), source=SOURCE_ORGANIZATION_AI_DRAFT)
    if refusal:
        raise HTTPException(status_code=429, detail=refusal)
    current = await org_context.current_version(db)
    try:
        draft = await ai.draft_with_ai(
            db,
            user_id=admin.id,
            inputs=inputs,
            current=org_context.parse_profile(current.profile if current else {}),
            based_on_version=current.version if current else None,
        )
    except (ai.AiDraftError, ValueError) as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await db.rollback()
    return AiDraftOrganizationContextResponse(
        based_on_version=draft.based_on_version,
        proposals=[AiDraftProposal(**p.as_dict()) for p in draft.proposals],
        not_supported=draft.not_supported,
        suggested_pirs=draft.suggested_pirs,
        unavailable=draft.unavailable,
        notes=draft.notes,
        usage=draft.usage,
    )


class OrganizationContextProposalResponse(BaseModel):
    id: str
    organization_id: str | None
    kind: Literal["fields", "new_tracked"]
    #: ``fields``: ``{field, value, basis, current, conflict}``; ``new_tracked``: ``{name, relationship, criticality, basis}``.
    proposals: list[dict[str, Any]]
    based_on_version: int | None
    status: str
    author_user_id: str | None
    conversation_id: str | None
    created_at: datetime


class DecideOrganizationContextProposalRequest(BaseModel):
    #: The fields (or organization names) accepted; empty rejects the proposal.
    accept: list[str] = []
    #: ``new_tracked``: accepted name -> the OpenCTI Organization picked (over the draft's own match).
    opencti_ids: dict[str, str] = {}


class DecideOrganizationContextProposalResponse(BaseModel):
    status: Literal["accepted", "rejected"]
    #: The profile version an accepted ``fields`` proposal saved.
    version: int | None
    #: The tracked organizations an accepted ``new_tracked`` proposal created (monitoring off).
    created: list[str]


@router.get("/proposals", response_model=list[OrganizationContextProposalResponse])
async def list_organization_context_proposals(
    status: Literal["pending", "accepted", "rejected"] = Query(default="pending"),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> list[OrganizationContextProposalResponse]:
    """The changes proposed from chat, newest first (administrators; #9484, S-a2)."""
    from app.services.organization_context_proposals import list_proposals

    return [
        OrganizationContextProposalResponse(
            id=str(row.id),
            organization_id=str(row.organization_id) if row.organization_id else None,
            kind=row.kind,  # type: ignore[arg-type]
            proposals=list(row.proposals or []),
            based_on_version=row.based_on_version,
            status=row.status,
            author_user_id=str(row.author_user_id) if row.author_user_id else None,
            conversation_id=str(row.conversation_id) if row.conversation_id else None,
            created_at=row.created_at,
        )
        for row in await list_proposals(db, status=status, limit=limit)
    ]


@router.post("/proposals/{proposal_id}/decide", response_model=DecideOrganizationContextProposalResponse)
async def decide_organization_context_proposal(
    proposal_id: uuid.UUID,
    body: DecideOrganizationContextProposalRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> DecideOrganizationContextProposalResponse:
    """Accept the named entries of a pending proposal, or reject it with none (administrators).

    Accepting fields saves the next profile version with source ``ai_draft``;
    accepting organizations creates them tracked, monitoring off. 404 for an
    unknown proposal, 409 for one already decided or a version saved at the
    same time, 422 naming an entry that is not in the proposal.
    """
    from app.models.organization_context import OrganizationContextProposal
    from app.services import organization_context_proposals as proposals

    row = await db.get(OrganizationContextProposal, proposal_id, with_for_update=True)
    if row is None:
        raise HTTPException(status_code=404, detail="No such proposal.")
    if row.status != "pending":
        raise HTTPException(status_code=409, detail=f"This proposal is already {row.status}.")
    try:
        outcome = await proposals.decide(
            db, row, admin_user_id=admin.id, accept=body.accept, opencti_ids=body.opencti_ids
        )
        await db.commit()
    except proposals.ProposalError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another version was saved at the same time. Reload and decide again."
        ) from None
    return DecideOrganizationContextProposalResponse(**outcome)


@router.post("/draft", response_model=DraftOrganizationContextResponse)
async def draft_organization_context(
    body: DraftOrganizationContextRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> DraftOrganizationContextResponse:
    """Propose a profile from what OpenCTI, OpenAEV and OpenCRQ hold (administrators).

    Only the empty fields of the current profile are filled; nothing is
    saved: the administrator reviews the draft and saves it with ``PUT``
    and source ``draft``.
    """
    from app.services.organization_context_draft import draft_profile

    draft, version = await draft_profile(db, user_id=admin.id, tenant_id=body.tenant_id)
    return DraftOrganizationContextResponse(
        based_on_version=version,
        profile=draft.profile.model_dump(mode="json"),
        filled=draft.filled,
        unavailable=draft.unavailable,
        missing_fields=org_context.missing_fields(draft.profile),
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
    source: Literal[
        "openaev",
        "opencti",
        "opencrq",
        "intune",
        "defender",
        "tanium",
        "crowdstrike",
        "servicenow",
        "github",
        "gitlab",
        "wiz",
        "aws",
        "azure",
        "runzero",
        "gcp",
        "tenable",
        "qualys",
        "rapid7",
        "kubernetes",
        "entra",
        "okta",
        "prisma_cloud",
        "sentinelone",
        "snyk",
    ]
    filters: dict[str, Any] = {}
    #: The asset type of the batch, for a source without a type taxonomy (OpenCTI Systems).
    batch_type: str = ""
    #: Optional: the profile version the dialog opened on; another save since is 409.
    based_on_version: int | None = None
    #: Remove the rows this source wrote before that it no longer returns (default: kept).
    remove_gone: bool = False


class ImportPreviewResponse(BaseModel):
    based_on_version: int | None
    plan: dict[str, Any]
    applied: bool = False
    version: int | None = None


@router.get("/import/sources", response_model=ImportSourcesResponse)
async def list_organization_import_sources(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> ImportSourcesResponse:
    """Which platform can feed each profile section for this administrator, and why not (#11780)."""
    from app.services import organization_context_import as imp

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
    source: Literal[
        "openaev",
        "opencti",
        "opencrq",
        "intune",
        "defender",
        "tanium",
        "crowdstrike",
        "servicenow",
        "github",
        "gitlab",
        "wiz",
        "aws",
        "azure",
        "runzero",
        "gcp",
        "tenable",
        "qualys",
        "rapid7",
        "kubernetes",
        "entra",
        "okta",
        "prisma_cloud",
        "sentinelone",
        "snyk",
    ],
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> ImportFilterOptionsResponse:
    """The values each import filter offers in that platform, so the dialog picks instead of typing (#11886)."""
    from app.services import organization_context_import as imp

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
    """Import one section from one platform and save the next profile version (#11780).

    The source is read whole, page by page, whatever its size (#3923: no preview
    step, no run cap). A platform that cannot be read is 422 with its reason,
    nothing saved; another save since *based_on_version* (when given) is 409.
    The import dialog starts a background job instead (``POST /import/jobs``, #5216);
    this call stays for the short reads that wait on their answer (the OpenAEV group refresh).
    """
    from app.services import organization_import_jobs as jobs

    try:
        outcome = await jobs.apply_import(
            db,
            admin,
            section=body.section,
            source=body.source,
            filters=body.filters,
            batch_type=body.batch_type,
            remove_gone=body.remove_gone,
            based_on_version=body.based_on_version,
        )
    except jobs.ImportRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from None
    return ImportPreviewResponse(
        based_on_version=outcome.based_on_version,
        plan=outcome.plan.as_dict(),
        applied=outcome.applied,
        version=outcome.version,
    )


class ImportJobRequest(ImportRequest):
    #: The dialog also saves a sync of this import (said on the job, the sync itself is POST /syncs).
    keep_in_sync: bool = False


class ImportJobResponse(BaseModel):
    """A platform import run in the background (#5216)."""

    id: str
    section: str
    source: str
    #: ``queued``, ``running``, ``done`` or ``failed``.
    state: str
    keep_in_sync: bool = False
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
    admin: User = Depends(require_admin),
) -> ImportJobResponse:
    """Start the import of one section from one platform in the background (#5216); answers at once.

    The job reads and saves as :func:`apply_organization_import` does, under a hard timeout, and tells
    the administrator when it ends. A run of the same section and source in progress is answered as is
    (``started`` false): two never overlap.
    """
    from app.services import organization_import_jobs as jobs

    try:
        job, started = await jobs.start(
            admin,
            section=body.section,
            source=body.source,
            filters=body.filters,
            batch_type=body.batch_type,
            remove_gone=body.remove_gone,
            keep_in_sync=body.keep_in_sync,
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
    from app.services import organization_import_jobs as jobs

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
    from app.services import organization_import_jobs as jobs

    answers = [ImportJobResponse(**job) for job in await jobs.list_jobs()]
    if not reader.is_admin:
        # #5131: a reader follows the runs; the starting administrator's address stays with administrators.
        answers = [answer.model_copy(update={"started_by_email": None}) for answer in answers]
    return answers


class OrganizationSyncRequest(BaseModel):
    #: A section of the import, or ``all`` for the global schedule that runs every section sync.
    section: Literal["assets", "asset_groups", "software", "primary_assets", "pirs", "all"]
    source: Literal[
        "openaev",
        "opencti",
        "opencrq",
        "intune",
        "defender",
        "tanium",
        "crowdstrike",
        "servicenow",
        "github",
        "gitlab",
        "wiz",
        "aws",
        "azure",
        "runzero",
        "gcp",
        "tenable",
        "qualys",
        "rapid7",
        "kubernetes",
        "entra",
        "okta",
        "prisma_cloud",
        "sentinelone",
        "snyk",
        "",
    ] = ""
    filters: dict[str, Any] = {}
    batch_type: str = ""
    #: A deletion upstream deletes the row here (default since #1134).
    remove_gone: bool = True
    #: The source ids this sync never imports (#1134); omitted: the stored list is kept.
    excluded_external_ids: list[str] | None = None
    #: inbound: the platform is the master; outbound: the XTM One list is (#1134 S3, GET /syncs/directions).
    #: Omitted: the stored direction is kept (inbound for a new sync), so an edit never resets an outbound sync.
    direction: Literal["inbound", "outbound"] | None = None
    frequency: Literal["hourly", "daily", "weekly"] = "daily"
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
    from app.services import organization_context_sync as osync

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
    from app.services import organization_context_sync as osync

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
    from app.services import organization_context_import as imp
    from app.services import organization_context_outbound as outbound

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
    from app.services import ctem_access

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
    from app.services import organization_context_sync as osync

    return [await _sync_response(db, row, admin=reader.is_admin) for row in await osync.all_syncs(db, scope)]


@router.post("/syncs", response_model=OrganizationSyncResponse, status_code=201)
async def create_organization_sync(
    body: OrganizationSyncRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> OrganizationSyncResponse:
    """Keep one section in sync with one platform on a schedule, or schedule them all (#11913)."""
    from app.models.organization_context import OrganizationContextSync
    from app.services import organization_context_sync as osync
    from app.services.audit import log_audit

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
    from app.models.organization_context import OrganizationContextSync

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
    rows: Literal["leave", "release", "purge"] = "leave",
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> None:
    """Stop and remove a sync (#11913); *rows* says what becomes of the rows it wrote (#1276).

    ``leave`` (the default, unchanged for every caller) keeps them as they are; ``release`` keeps
    them and hands them to people (editable, provenance kept in the saved version); ``purge``
    removes only the rows this sync wrote, never a row a person or another source wrote.
    """
    from app.services.audit import log_audit

    row = await _sync_or_404(db, sync_id)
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
    await db.delete(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="Another version was saved at the same time. Delete it again."
        ) from None


#: How the audit summary names what became of a deleted sync's rows.
_ROWS_VERB = {"leave": "kept", "release": "kept and handed to people", "purge": "purged"}


async def _save_rows_plan(
    db: AsyncSession, admin: User, *, source: str, mode: str, sync: Any = None
) -> dict[str, Any] | None:
    """Purge or release a source's rows (one sync's when *sync* is given) as a new version; the caller commits."""
    from app.services import organization_context_sources as osources

    # The asset lists come from the records (#1543): a plan on the stored JSON would re-save stale lists.
    _current, base = await org_context.current_profile(db)
    try:
        plan = osources.plan_rows(
            base,
            source=source,
            mode=mode,
            sync_id=str(sync.id) if sync is not None else "",
            fields=osources.sync_fields(sync.section) if sync is not None else None,
        )
    except osources.SourceRefusedError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if not plan.count or plan.profile is None:
        return plan.as_dict()
    label = f"sync {sync.section} from {osources.display_name(osources.source_key(source))}" if sync is not None else ""
    sources = {
        attr: {"source": plan.source, "basis": osources.plan_basis(plan, who=admin.email, sync_label=label)}
        for attr in plan.touched
    }
    saved = await org_context.save_version(db, plan.profile, source="draft", author_user_id=admin.id, sources=sources)
    return {**plan.as_dict(), "version": saved.version}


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
    mode: Literal["release", "purge"] = "purge",
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> RowsPlanResponse:
    """What deleting a sync with *mode* would do to the rows it wrote; nothing saved (#1276)."""
    from app.services import organization_context_sources as osources

    row = await _sync_or_404(db, sync_id)
    _current, base = await org_context.current_profile(db)
    if not row.source:
        return RowsPlanResponse(source="", mode=mode, count=0, counts={}, rows={}, kept_elsewhere={})
    plan = osources.plan_rows(
        base, source=row.source, mode=mode, sync_id=str(row.id), fields=osources.sync_fields(row.section)
    )
    return RowsPlanResponse(**plan.as_dict())


class SyncHistoryEntry(BaseModel):
    at: datetime
    action: str
    by: str | None = None
    summary: str
    trigger: str = ""
    added: int | None = None
    updated: int | None = None
    removed: int | None = None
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
    from app.services import organization_context_sources as osources

    await _sync_or_404(db, sync_id)
    return [SyncHistoryEntry(**entry) for entry in await osources.sync_history(db, sync_id, limit=limit)]


class OrganizationSourceResponse(BaseModel):
    key: str
    #: ``platform``, ``agent`` (an agent or a partner writing through the API), ``csv``, ``api`` or ``manual``.
    kind: str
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
    """Every source of rows of the profile, with its kind, name, rows per field and syncs (#1276)."""
    from app.services import organization_context_sources as osources
    from app.services import organization_context_sync as osync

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
    mode: Literal["release", "purge"] = "purge",
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> RowsPlanResponse:
    """What purging or releasing every row of *source* would do; nothing saved (#1276)."""
    from app.services import organization_context_sources as osources

    _current, base = await org_context.current_profile(db)
    try:
        plan = osources.plan_rows(base, source=source, mode=mode)
    except osources.SourceRefusedError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return RowsPlanResponse(**plan.as_dict())


class SourceRowsRequest(BaseModel):
    mode: Literal["release", "purge"] = "purge"


@router.post("/sources/{source}/rows", response_model=RowsPlanResponse)
async def apply_organization_source_rows(
    source: str,
    body: SourceRowsRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> RowsPlanResponse:
    """Purge or release every row *source* wrote (an agent, a partner, a CSV import), as a new version (#1276)."""
    from app.services.audit import log_audit

    outcome = await _save_rows_plan(db, admin, source=source, mode=body.mode) or {}
    if outcome.get("version") is not None:
        await log_audit(
            db,
            user=admin,
            action="delete" if body.mode == "purge" else "update",
            entity_type="organization_context",
            entity_name=source[:200],
            summary=f"Organization rows of {source} {_ROWS_VERB[body.mode]}: {outcome.get('count', 0)}"[:500],
            details=outcome,
        )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Another version was saved at the same time. Try again.") from None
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
    from app.services import organization_context_sync as osync
    from app.services.audit import log_audit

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


class SetupPromptResponse(BaseModel):
    #: True when the caller must be shown the proposal now.
    propose: bool
    #: The instance's recorded answer to the current version (``started``, ``later``,
    #: ``dismissed``), ``None`` while unanswered.
    outcome: str | None
    answered_at: datetime | None
    #: The setup version this build carries (``ctem-loop-1``).
    version: str
    #: The version the instance last answered (``legacy`` for the unversioned #9173 answer).
    answered_version: str | None = None
    #: Whether an organization profile was ever saved (the flow opens on that step when not).
    has_profile: bool = False
    #: Step key -> ``done`` or ``skipped`` for the current version (the flow resumes past them).
    steps: dict[str, str] = {}


class AnswerSetupPromptRequest(BaseModel):
    outcome: Literal["started", "later", "dismissed"]


if TYPE_CHECKING:
    from app.services.organization_setup_prompt import SetupPromptState


class SetupStepRequest(BaseModel):
    step: Literal["organization", "modules", "ecosystem", "gates", "preview", "enable"]
    state: Literal["done", "skipped"]


def _setup_response(state: SetupPromptState, *, has_profile: bool) -> SetupPromptResponse:
    return SetupPromptResponse(
        propose=state.propose,
        outcome=state.outcome,
        answered_at=state.answered_at,
        version=state.version,
        answered_version=state.answered_version,
        has_profile=has_profile,
        steps=dict(state.steps),
    )


@router.get("/setup-prompt", response_model=SetupPromptResponse)
async def get_setup_prompt(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> SetupPromptResponse:
    """Whether the first-connection setup is proposed to the caller (#9173 S3, versioned by #1087).

    Every signed-in user may ask; only an administrator of an XTM One
    platform on an instance that never answered the current setup version
    gets ``propose: true`` (at install, and once after an upgrade carrying a
    new version). A non-administrator reads ``propose: false`` and no step.
    A row read, no write.
    """
    from app.api.v1.platform_settings_helpers import get_platform_settings
    from app.core.config import settings
    from app.services import organization_setup_prompt as prompt

    row = await get_platform_settings(db)
    is_admin = bool(user.is_admin)
    propose = prompt.should_propose(is_admin=is_admin, is_xtm_one=settings.is_xtm_one, row=row)
    state = prompt.state_of(propose=propose, row=row)
    if not (is_admin and settings.is_xtm_one):
        return SetupPromptResponse(propose=False, outcome=None, answered_at=None, version=state.version)
    return _setup_response(state, has_profile=await prompt.has_saved_profile(db))


@router.post("/setup-prompt", response_model=SetupPromptResponse)
async def answer_setup_prompt(
    body: AnswerSetupPromptRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> SetupPromptResponse:
    """Record the instance's answer to the current setup version, once (administrators, audited).

    The first answer to a version wins; a later call answers the recorded state unchanged.
    """
    from app.api.v1.platform_settings_helpers import get_platform_settings
    from app.services import organization_setup_prompt as prompt
    from app.services.audit import log_audit

    row = await get_platform_settings(db)
    if prompt.record_answer(row, outcome=body.outcome, user_id=admin.id):
        await log_audit(
            db,
            user=admin,
            action="configure",
            entity_type="organization_context",
            entity_name="setup_prompt",
            summary=f"Answered the setup proposal {prompt.SETUP_VERSION}: {body.outcome}",
            details={"outcome": body.outcome, "version": prompt.SETUP_VERSION},
        )
    await db.commit()
    state = prompt.state_of(propose=False, row=row)
    return _setup_response(state, has_profile=await prompt.has_saved_profile(db))


@router.put("/setup-prompt/steps", response_model=SetupPromptResponse)
async def record_setup_step(
    body: SetupStepRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> SetupPromptResponse:
    """Record one step of the guided setup as done or skipped (administrators, #1087).

    Each step saves on its own so leaving the flow midway loses nothing; the
    next opening resumes past the recorded steps. A progress record only: the
    step's own change (profile, slot binding, autonomy, enable) goes through
    its own endpoint and its own audit.
    """
    from app.api.v1.platform_settings_helpers import get_platform_settings
    from app.services import organization_setup_prompt as prompt

    row = await get_platform_settings(db)
    prompt.record_step(row, step=body.step, state=body.state)
    await db.commit()
    state = prompt.state_of(propose=prompt.should_propose(is_admin=True, is_xtm_one=True, row=row), row=row)
    return _setup_response(state, has_profile=await prompt.has_saved_profile(db))


@router.delete("/setup-prompt", response_model=SetupPromptResponse)
async def reset_setup_prompt(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> SetupPromptResponse:
    """Forget the answer and step progress of the setup proposal (administrators, audited).

    Settings > Platform "Reset onboarding": the guided setup is proposed again
    to administrators from its first step, as after a fresh install. Only the
    proposal state is cleared; the organization profile, integrations, fleets,
    automations and slot bindings are not changed. XTM One mode only: in
    Copilot mode there is no setup to propose, so the call is refused (409).
    """
    from app.api.v1.platform_settings_helpers import get_platform_settings
    from app.core.config import settings
    from app.services import organization_setup_prompt as prompt
    from app.services.audit import log_audit

    if settings.is_copilot_like:
        raise HTTPException(status_code=409, detail="The guided setup exists in XTM One mode only.")
    row = await get_platform_settings(db)
    if prompt.reset_answer(row):
        await log_audit(
            db,
            user=admin,
            action="configure",
            entity_type="organization_context",
            entity_name="setup_prompt",
            summary=f"Reset the setup proposal {prompt.SETUP_VERSION}",
            details={"version": prompt.SETUP_VERSION},
        )
    await db.commit()
    state = prompt.state_of(propose=prompt.should_propose(is_admin=True, is_xtm_one=True, row=row), row=row)
    return _setup_response(state, has_profile=await prompt.has_saved_profile(db))
