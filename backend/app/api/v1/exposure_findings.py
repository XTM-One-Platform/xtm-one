# SPDX-License-Identifier: Apache-2.0

"""Exposure findings API (#4642): read the findings each source read, switch an integration's intake.

XTM One mode only, administrators only (the destinations reads: every CTEM right, #5130), no model call. ``GET /`` pages the
findings newest sighting first with the filter the distributors' preview uses
(``services/exposure_findings.FindingFilter``); ``GET /intake`` lists each
integration's intake switch; ``PUT /intake/{integration_id}`` switches it; ``POST
/intake/{integration_id}/read-now`` reads a code source now (#5342). The
CTEM routing (``/ctem-signals/sources``) is unchanged and separate. The design:
``dev-docs/exposure-findings.md``.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.core.config import settings
from app.core.database import get_db
from app.models.exposure_finding import FINDING_KINDS, FINDING_STATES
from app.models.user import User
from app.services import exposure_findings as findings
from app.services.exposure_finding_page import with_pages
from app.services.organizations import get_primary

router = APIRouter()

FindingKind = Literal[FINDING_KINDS]  # type: ignore[valid-type]
FindingState = Literal[FINDING_STATES]  # type: ignore[valid-type]


def _require_xtm_one() -> None:
    if settings.is_copilot_like:
        raise HTTPException(status_code=404, detail="Exposure findings are only available in XTM One mode")


async def require_ctem_reader(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> User:
    """A read of the signals configuration (#5130): an administrator or a CTEM view or decide right, else 403.

    The Destinations tab is shown read only to a CTEM viewer; every write of this API stays ``require_admin``.
    """
    from app.services.ctem.core import access as ctem_access

    _require_xtm_one()
    reason = await ctem_access.refusal(db, user, write=False)
    if reason is not None:
        raise HTTPException(status_code=403, detail=reason)
    return user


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
    primary = await get_primary(db)
    if primary is None:
        # No organization context (optional, #5020): every finding belongs to one, so none exists yet.
        return {"findings": [], "next_cursor": None, "total": 0}
    page = await findings.list_findings(db, primary.id, flt, limit=limit, cursor=after)
    return {**page, "findings": await with_pages(db, page["findings"])}


@router.get("/by-day")
async def count_exposure_findings_by_day(
    since: datetime = Query(..., description="The first UTC day counted"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_ctem_reader),
) -> dict[str, Any]:
    """The findings first seen each UTC day since *since*, by kind and provider (#5598), counts only.

    The signals configuration Overview draws it beside the signals per day; every CTEM right reads it (#5130).
    """
    primary = await get_primary(db)
    if primary is None:
        return {"rows": []}
    return {"rows": await findings.findings_by_day(db, primary.id, since=since)}


@router.get("/by-source")
async def list_source_findings(
    provider: str = Query(..., min_length=1, max_length=40, description="The source's provider"),
    integration_id: str = Query(default="", max_length=64, description="Its integration; empty: every integration"),
    kind: list[FindingKind] = Query(default=[]),
    state: list[FindingState] = Query(default=[]),
    severity: list[str] = Query(default=[]),
    seen_since: datetime | None = None,
    q: str = Query(default="", max_length=100),
    sort: str = Query(default="last_seen"),
    direction: Literal["asc", "desc"] = "desc",
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=findings.SOURCE_PAGE_MAX),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_ctem_reader),
) -> dict[str, Any]:
    """One page of the findings one signal source produced (#5213, the source page's Findings table).

    Read by every CTEM right, as the source page itself (#5130); organization-scoped; each row carries the case its
    signal joined. Sorted and offset-paged on the server, with the total of every match.
    """
    if sort not in findings.SOURCE_SORT_KEYS:
        raise HTTPException(status_code=400, detail=f"Unknown sort: {sort}")
    flt = findings.FindingFilter(
        providers=(provider,),
        integration_ids=(integration_id,) if integration_id else (),
        kinds=tuple(kind),
        states=tuple(state),
        severities=tuple(severity),
        seen_since=seen_since,
        query=q.strip(),
    )
    primary = await get_primary(db)
    if primary is None:
        return {"findings": [], "total": 0}
    page = await findings.list_source_findings(
        db, primary.id, flt, sort=sort, direction=direction, offset=offset, limit=limit
    )
    return {**page, "findings": await with_pages(db, page["findings"])}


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
    from app.services.ctem.signals.source_paths import PATH_SOURCES

    kinds: dict[str, set[str]] = {}
    paths: dict[str, set[str]] = {}
    for path, sources in PATH_SOURCES.items():
        for s in sources:
            paths.setdefault(s.provider, set()).add(path)
            if path in findings.PATH_KINDS:
                kinds.setdefault(s.provider, set()).add(findings.stored_kind(s.provider, path))
    rows = (
        await db.execute(
            select(Integration.id, Integration.provider, Integration.name, Integration.status).where(
                Integration.provider.in_(sorted(paths))
            )
        )
    ).all()
    from app.services import exposure_finding_inventory

    states = await findings.intake_states(db)
    options = await exposure_finding_inventory.modes(db)
    primary = await get_primary(db)
    try:
        counts = await findings.intake_counts(db, primary.id) if primary is not None else {}
    except findings.IntakeCountsUnavailableError as exc:
        # #6303: a timed-out count is an error state, never every source at zero findings.
        raise HTTPException(status_code=503, detail={"code": exc.code, "message": str(exc)}) from None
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
                # #5219 S4: what an unmatched finding's asset becomes (match only unless set to create).
                exposure_finding_inventory.STATE_KEY: options.get(
                    str(iid).lower(), exposure_finding_inventory.MATCH_ONLY
                ),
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


class AssetsFromFindings(BaseModel):
    mode: Literal["match_only", "create"]


@router.put("/intake/{integration_id}/assets-from-findings")
async def set_assets_from_findings(
    integration_id: uuid.UUID,
    body: AssetsFromFindings,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """#5219 S4: one source's "Assets from findings" option, applied at its next read.

    ``match_only`` (default): a finding on no inventory asset is kept and pushable, no asset is created.
    ``create``: its asset is created in the inventory from the finding's identity keys, owned by the source,
    and removed once no open finding of that source sits on it or another source holds it.
    """
    _require_xtm_one()
    from app.models.integration import Integration
    from app.services import exposure_finding_inventory

    integration = await db.get(Integration, integration_id)
    if integration is None:
        raise HTTPException(status_code=404, detail="Integration not found")
    out = await exposure_finding_inventory.set_mode(
        db, integration_id, provider=str(integration.provider), mode=body.mode, actor=str(user.id)
    )
    await db.commit()
    return out


@router.post("/intake/{integration_id}/read-now", status_code=202)
async def read_exposure_intake_now(
    integration_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """#5342: start the findings read of one code source integration now (GitHub, GitLab), as its daily read.

    Detached: answers the job at once; the run lands on the intake row (the Sources row) as the daily read's.
    409 with the running job while a read of that provider runs, 409 when the intake is off or the integration
    not connected, 400 for a provider no findings reader reads, 404 for an unknown integration.
    """
    _require_xtm_one()
    from app.services.ctem.sources import code_findings_sync as code_sync

    try:
        job = await code_sync.start_read_now(db, integration_id, trigger="read_now", actor=str(user.id))
    except code_sync.ReadNowRefusedError as exc:
        detail: Any = {"message": exc.message, "job": exc.job} if exc.job is not None else exc.message
        raise HTTPException(status_code=exc.status, detail=detail) from None
    return {"job": job}


# ── destinations (#4645, distribution S5) ─────────────────────────────────


@router.get("/destinations")
async def list_exposure_destinations(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_ctem_reader),
) -> dict[str, Any]:
    """Each outbound sync that pushes findings: its state (ok, error, never run, or not supported by its module),
    the counts of its last run, its last good push and the sources purged from it."""
    _require_xtm_one()
    from app.models.organization_profile import OrganizationContextSync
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


# --------------------------------------------------------------------------- the Destinations tab (#4787)


class DestinationEnable(BaseModel):
    """The Enable dialog: who XTM One acts as in the module and the ``finding_*`` filters of the push."""

    run_as_user_id: uuid.UUID | None = None
    filters: dict[str, Any] = Field(default_factory=dict)


async def _module_call(fn: Any) -> Any:
    from app.services.exposure_destinations import DestinationRefusedError
    from app.services.module_run_as import RunAsRefusedError

    try:
        return await fn()
    except DestinationRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from None
    except RunAsRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None


async def _run_as(db: AsyncSession, user: User, module: str, raw: Any) -> uuid.UUID:
    from app.services import module_run_as

    return await module_run_as.resolve(db, actor=user, raw=raw, providers=[module])


@router.get("/destination-modules")
async def list_destination_modules(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_ctem_reader),
) -> dict[str, Any]:
    """One card per module (OpenCRQ, OpenCTI, OpenAEV): not connected, unreachable, not supported, off, on or paused.

    ``layer_providers`` (#5173): the open findings of the layer per provider key, what the Sources choices list.
    """
    _require_xtm_one()
    from app.services import exposure_destinations as dest
    from app.services import exposure_distribution as distribution

    primary = await get_primary(db)
    return {
        "modules": [await dest.module_view(db, m, user.id) for m in distribution.DESTINATIONS],
        "not_supported_text": distribution.NOT_SUPPORTED,
        "layer_providers": await findings.open_by_provider(db, primary.id) if primary is not None else {},
    }


@router.get("/destination-modules/opencti/markings")
async def list_opencti_destination_markings(
    run_as_user_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """The OpenCTI marking definitions the run-as user reaches: what the Enable dialog offers to set (#4944)."""
    _require_xtm_one()
    from app.services import exposure_destinations as dest
    from app.services import exposure_distribution as distribution

    async def go() -> dict[str, Any]:
        # The destination whose push carries markings: the filters its Enable dialog writes say which.
        module = next(m for m in distribution.DESTINATIONS if dest.MARKINGS_KEY in dest.filter_keys(m))
        run_as = await _run_as(db, user, module, run_as_user_id)
        return {"markings": await dest.opencti_markings(db, run_as)}

    out: dict[str, Any] = await _module_call(go)
    await db.rollback()  # a read: nothing to keep
    return out


@router.post("/destination-modules/{module}/preview")
async def preview_destination_module(
    module: str,
    body: DestinationEnable,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """What enabling would push and withdraw with these filters: the run planned with apply=false, nothing written."""
    _require_xtm_one()
    from app.services import exposure_destinations as dest

    async def go() -> dict[str, Any]:
        dest.check_module(module)
        run_as = await _run_as(db, user, module, body.run_as_user_id)
        return await dest.preview(db, module, run_as=run_as, finding=dest.clean_filters(module, body.filters))

    out: dict[str, Any] = await _module_call(go)
    await db.rollback()  # the plan writes nothing; a read-only session is left clean
    return out


@router.post("/destination-modules/{module}/enable")
async def enable_destination_module(
    module: str,
    body: DestinationEnable,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Switch findings on for the module with these filters and run-as; the outbound assets sync is created when absent."""
    _require_xtm_one()
    from app.services import exposure_destinations as dest
    from app.services.dashboard_platform import PLATFORM_NAMES

    async def go() -> Any:
        dest.check_module(module)
        name = PLATFORM_NAMES[module]
        run_as = await _run_as(db, user, module, body.run_as_user_id)
        connected, supported, unreachable = await dest.readiness(db, module, run_as)
        if not connected:
            raise dest.DestinationRefusedError(400, f"{name} is not connected for the run-as user")
        if unreachable:
            raise dest.DestinationRefusedError(502, f"{name} did not answer: {unreachable}")
        if not supported:
            raise dest.DestinationRefusedError(409, "Module does not support this push yet")
        return await dest.enable(db, module, run_as=run_as, finding=dest.clean_filters(module, body.filters))

    row = await _module_call(go)
    await _audit_destination(db, user, row, f"Enabled the findings push to {module}")
    await db.commit()
    return await dest.module_view(db, module, user.id)


async def _module_sync_or_404(db: AsyncSession, module: str) -> Any:
    from app.services import exposure_destinations as dest

    if module not in dest.SWITCH:
        raise HTTPException(status_code=404, detail=f"Unknown destination module: {module}")
    row = await dest.module_sync(db, module)
    if row is None:
        raise HTTPException(status_code=404, detail="This destination is not set up")
    return row


async def _audit_destination(db: AsyncSession, user: User, row: Any, summary: str) -> None:
    from app.services.audit import log_audit

    await db.flush()
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="organization_context_sync",
        entity_id=row.id,
        entity_name=f"{row.section} to {row.source}",
        summary=summary[:500],
    )


# Declared before the pause / resume / disable route: its {action} would match "sync-now" and refuse it (422).
@router.post("/destination-modules/{module}/sync-now")
async def sync_destination_module_now(
    module: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Queue the destination's run for the scheduler's next tick (#5058): 409 when off or paused, nothing
    queued twice while a run is queued or running. The card polls ``run_status`` until the run lands."""
    _require_xtm_one()
    from app.services import exposure_destinations as dest

    row = await _module_sync_or_404(db, module)

    async def go() -> bool:
        return await dest.sync_now(row, module)

    # A run already queued or running writes nothing, so nothing is rolled back: a rollback would expire the
    # session's rows (the user included) and the view would lazy-load them outside the greenlet (UX r1 B1).
    if await _module_call(go):
        await _audit_destination(db, user, row, f"Queued a sync now of the findings push to {module}")
        await db.commit()
    return await dest.module_view(db, module, user.id)


@router.post("/destination-modules/{module}/{action}")
async def switch_destination_module(
    module: str,
    action: Literal["pause", "resume", "disable"],
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Pause (nothing pushed or withdrawn), resume, or disable (the next run withdraws what XTM One pushed)."""
    _require_xtm_one()
    from app.services import exposure_destinations as dest

    row = await _module_sync_or_404(db, module)
    if action == "disable":
        dest.disable(row, module)
    else:
        dest.set_paused(row, paused=action == "pause")
    done = {"pause": "Paused", "resume": "Resumed", "disable": "Disabled"}[action]
    await _audit_destination(db, user, row, f"{done} the findings push to {module}")
    await db.commit()
    return await dest.module_view(db, module, user.id)


async def _destination_or_404(db: AsyncSession, sync_id: uuid.UUID) -> Any:
    from app.models.organization_profile import OrganizationContextSync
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


async def _opencrq_page(db: AsyncSession, found: dict[str, Any], _viewer: User) -> str | None:
    from app.services.exposure_finding_opencrq_link import opencrq_finding_url

    return await opencrq_finding_url(db, found)


async def _openaev_page(db: AsyncSession, found: dict[str, Any], viewer: User) -> str | None:
    from app.services.exposure_finding_openaev_link import openaev_finding_url

    return await openaev_finding_url(db, found, str(viewer.id)) if viewer is not None else None


#: Product -> the page of a finding there, as the viewer reaches it: one field of ``GET /{finding_id}`` each.
FINDING_PAGES: dict[str, Callable[[AsyncSession, dict[str, Any], User], Awaitable[str | None]]] = {
    "opencrq": _opencrq_page,
    "openaev": _openaev_page,
}


# Declared last: a static path above (``/intake``, ``/destinations``) is never read as a finding id.
@router.get("/{finding_id}")
async def get_exposure_finding(
    finding_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_ctem_reader),
) -> dict[str, Any]:
    """One finding for its page (#5596): every field of the row, the inventory asset it sits on (``asset_id``,
    ``asset_name``), every case its signals joined (``cases``), where it opens at its source (``source_page``:
    ``{url, opens}`` or ``None``, #7485), when a destination pushed it to OpenCRQ its page
    there (``opencrq``: ``{url}`` or ``None``) and, when OpenAEV holds the same CVE finding on the same asset, its
    page there read as the viewer (``openaev``: ``{url}`` or ``None``). Read by every CTEM right,
    organization-scoped."""
    primary = await get_primary(db)
    found = await findings.get_finding(db, primary.id, finding_id) if primary is not None else None
    if found is None:
        raise HTTPException(status_code=404, detail="Finding not found")
    pages: dict[str, dict[str, str] | None] = {}
    for product, page_of in FINDING_PAGES.items():
        url = await page_of(db, found, user)
        pages[product] = {"url": url} if url else None
    [shown] = await with_pages(db, [found])
    return {**shown, **pages}
