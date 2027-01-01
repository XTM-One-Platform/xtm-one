# SPDX-License-Identifier: Apache-2.0

"""CTEM signals API (#826): record, list and read the changes in exposure that start the loop.

XTM One mode only, no model call. ``POST`` records a signal for the caller,
idempotent on its dedupe key (the same key again answers ``created: false``
with ``last_seen_at`` moved). An administrator reads every signal of the
organization, as does a member of a group with a CTEM view or decide right;
anyone else gets 403 on every route (#2441). The rules are
``services/ctem/signals/signals.py``; the design ``dev-docs/ctem-signals.md``.
"""

from __future__ import annotations

import importlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.core.config import settings
from app.core.database import get_db
from app.models.ctem_signal import LENSES, SIGNAL_STATES, SUBJECT_KINDS, TRIGGER_PATHS
from app.models.user import User
from app.services.ctem.cases import case_publish, signal_admission, signal_record
from app.services.ctem.core import access as ctem_access
from app.services.ctem.core.loop_stream import publish_signal_update
from app.services.ctem.scoping import pending_events
from app.services.ctem.scoping import scope_gate_store as scope_gate
from app.services.ctem.signals import signals
from app.services.organizations import get_primary

router = APIRouter()

TriggerPath = Literal[TRIGGER_PATHS]  # type: ignore[valid-type]
Lens = Literal[LENSES]  # type: ignore[valid-type]
SignalState = Literal[SIGNAL_STATES]  # type: ignore[valid-type]
#: The states the list filters on: the stored ones and ``case_closed``, the signals of a closed case (#4241).
SignalFilterState = Literal[signals.SIGNAL_FILTER_STATES]  # type: ignore[valid-type]
#: What the list's ``state`` takes: a counted state or a home funnel stage view (``in_scope``, ``validated``, #4492).
SignalListFilter = Literal[signals.SIGNAL_LIST_FILTERS]  # type: ignore[valid-type]
SubjectKind = Literal[SUBJECT_KINDS]  # type: ignore[valid-type]


class SignalSource(BaseModel):
    provider: str = Field(min_length=1, max_length=40)
    external_id: str | None = Field(default=None, max_length=300)


class SignalSubject(BaseModel):
    kind: SubjectKind
    ref: str = Field(min_length=1, max_length=300)
    label: str | None = Field(default=None, max_length=300)


class SignalCreate(BaseModel):
    """One change in exposure; the lens defaults to the path's usual one."""

    trigger_path: TriggerPath
    lens: Lens | None = None
    source: SignalSource
    subject: SignalSubject
    observed_at: datetime | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    dedupe_key: str | None = Field(default=None, max_length=200)


def _require_xtm_one() -> None:
    if settings.is_copilot_like:
        raise HTTPException(status_code=404, detail="CTEM signals are only available in XTM One mode")


async def _reader(db: AsyncSession, user: User) -> str | None:
    """``None``: the organization's signals (an administrator, a CTEM view or decide right); 403 without a right (#2441)."""
    try:
        return await ctem_access.signal_reader(db, user)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None


async def _writer(db: AsyncSession, user: User) -> str | None:
    """``None``: acts on the organization's signals (an administrator, a CTEM decide right); else 403 (#2441)."""
    try:
        return await ctem_access.signal_writer(db, user)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None


async def _require_ctem_right(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    """Every route of the signal API: 403 for a person with no CTEM right (#2441), in XTM One mode."""
    if settings.is_copilot_like:
        return  # each route answers its own 404 there
    reason = await ctem_access.refusal(db, user, write=False)
    if reason is not None:
        raise HTTPException(status_code=403, detail=reason)


router.dependencies.append(Depends(_require_ctem_right))


#: Why no attack surface pass ran when the organization context was never filled (#5020).
NO_ORGANIZATION_SURFACE_REASON = "No organization context is set up, so the outside lens has no scope to read."


async def _organization_id(db: AsyncSession) -> uuid.UUID:
    primary = await get_primary(db)
    if primary is None:
        raise HTTPException(status_code=404, detail="No organization set up yet")
    return primary.id


@router.get("/counts")
async def count_ctem_signals(
    group_by: list[str] = Query(default=["state"]),
    recorded_since: datetime | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The signals the caller sees, counted by one or more ``COUNT_DIMENSIONS``, no signal rows.

    The home exposure funnel reads its stages from it, by source, lens or trigger path, so each
    stage nests in the one before it (``dev-docs/ctem-signals.md``). 422 on an unknown dimension.
    *recorded_since* keeps the signals created at or after it: the number tiles read their hourly
    buckets over the last 7 days only, never the whole history.

    No primary organization (the organization context is optional, #5020): every signal belongs
    to one, so none exists yet and the answer is an empty count, never a 404 the home cards would
    show as a failed read. An unknown dimension still answers 422.

    Grouped by ``source``, each row also names its ``providers`` (#6855): the stored source can join several
    (``shodan+censys``) or hold an old spelling, and the Overview counts the row for each provider, as the
    Sources table does.
    """
    _require_xtm_one()
    primary = await get_primary(db)
    if primary is None:
        unknown = [d for d in group_by if d not in signals.COUNT_DIMENSIONS]
        if unknown or not group_by:
            raise HTTPException(
                status_code=422, detail=f"group_by takes one or more of: {', '.join(signals.COUNT_DIMENSIONS)}"
            )
        return {"total": 0, "group_by": list(dict.fromkeys(group_by)), "rows": []}
    reader = await _reader(db, user)
    try:
        total, rows = await signals.count_signals(
            db,
            organization_id=primary.id,
            recorded_by=reader,
            group_by=group_by,
            recorded_since=recorded_since,
        )
    except signals.SignalError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if "source" in group_by:
        rows = [{**row, "providers": signals.stored_provider_keys(row["source"])} for row in rows]
    return {"total": total, "group_by": list(dict.fromkeys(group_by)), "rows": rows}


@router.get("/paths")
async def list_ctem_signal_paths(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The 12 trigger paths, their default lens, whether a listener feeds them, and the signals the caller sees per path.

    Each path also names its sources and whether each is bound for the caller,
    its status, and its signals of the last 30 days (#1189, the signal sources dialog).
    """
    _require_xtm_one()
    from app.services.ctem.signals.signal_sources import bound_sources, provider_integrations
    from app.services.ctem.sources import webhook_sources

    primary = await get_primary(db)
    counts: dict[str, dict[str, int]] = {}
    activity: dict[str, dict[str, Any]] = {}
    by_source: dict[str, dict[str, dict[str, Any]]] = {}
    quiet: dict[str, dict[str, Any]] = {}
    if primary is not None:
        from app.services.ctem.surface.attack_surface import quiet_reasons

        reader = await _reader(db, user)
        since = datetime.now(UTC) - timedelta(days=30)
        counts, activity, by_source = await signals.path_activity(
            db, organization_id=primary.id, recorded_by=reader, since=since
        )
        from app.services.ctem.scheduling import signal_purge as ctem_signal_purge

        job = await ctem_signal_purge.read_status() or {}
        replaying = job.get("state") == "running" and bool(job.get("resync"))
        quiet = await quiet_reasons(db, primary.id, resync_running=replaying)
    bound = await bound_sources(db, user.id)
    # #2736: each source names the integrations it reads, with their own state and switch.
    bound.integrations = await provider_integrations(db, user.id)
    own = await webhook_sources.list_sources(db)
    webhooks = webhook_sources.path_sources_of(own, await webhook_sources.refused(db, own), manages=user.is_admin)
    # #2642: path 6's own inventory evaluation says why the path records nothing.
    from app.services.ctem.cases.inventory_staleness import last_outcome

    evaluations = {"stale_asset": await last_outcome()}
    return {
        "paths": signals.path_catalog(
            counts,
            bound=bound,
            activity=activity,
            by_source=by_source,
            webhooks=webhooks,
            quiet=quiet,
            evaluations=evaluations,
        )
    }


@router.get("/score-criteria")
async def read_ctem_score_criteria(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """#7563: ``{cvss, epss, scoring_off}``: whether a configured source can give each score the policy may ask for.

    A criterion read ``false`` is not evaluated: the other ones decide the signal. ``scoring_off`` names the
    company-managed integration, ``{id, name}``, that is connected with its signal scoring off.
    """
    _require_xtm_one()
    from app.services.ctem.scoping import scope_gate_store

    return await scope_gate_store.score_criteria(db)


class SignalSourceEnable(BaseModel):
    """Switch one platform signal source on (#2434): its integration and the user it provisions as."""

    provider: str = Field(min_length=1, max_length=40)
    kind: str = Field(min_length=1, max_length=20)
    integration_id: uuid.UUID
    run_as_user_id: uuid.UUID


@router.get("/sources")
async def list_ctem_signal_sources(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The platform signal sources XTM One provisions, with switch, run-as, status and reason (#2434).

    Read by every CTEM right (the router's dependency, #5130): a viewer sees the configuration read only;
    the switches stay administrator routes. No credential is in the row.

    One row per provisioned ``(provider, kind)`` and connected integration of
    that provider; a source never switched on reads ``off``.
    """
    _require_xtm_one()
    from sqlalchemy import select

    from app.models.assignment import Assignment
    from app.models.ctem_signal_source import CtemSignalSource
    from app.models.integration import Integration
    from app.services.ctem.sources import platform_sources
    from app.services.integration_tools import get_integration_public_url

    providers = sorted({p for p, _ in platform_sources.PROVISIONED})
    # Legacy Threat response objects XTM One still holds, per integration of each provider whose
    # provisioning module counts them (#2627): the "Remove legacy objects" action shows only while
    # some are left.
    legacy_pending: dict[str, dict[str, int]] = {}
    for (provider, _), spec in platform_sources.PROVISIONED.items():
        count_legacy = getattr(importlib.import_module(spec.module), "legacy_pending", None)
        if count_legacy is not None and provider not in legacy_pending:
            legacy_pending[provider] = await count_legacy(db)
    integrations = (
        (
            await db.execute(
                select(Integration).where(Integration.provider.in_(providers)).order_by(Integration.created_at)
            )
        )
        .scalars()
        .all()
    )
    stored = {
        (r.provider, r.kind, str(r.integration_id)): r
        for r in (await db.execute(select(CtemSignalSource))).scalars().all()
    }
    configs = (
        (await db.execute(select(Assignment.trigger_config).where(Assignment.trigger_type == "integration_event")))
        .scalars()
        .all()
    )
    out: list[dict[str, Any]] = []
    names: dict[str, str | None] = {}
    for (provider, kind), spec in platform_sources.PROVISIONED.items():
        for integration in integrations:
            if integration.provider != provider:
                continue
            row = stored.get((provider, kind, str(integration.id)))
            item = (
                platform_sources.to_dict(row)
                if row is not None
                else {
                    "id": None,
                    "provider": provider,
                    "kind": kind,
                    "integration_id": str(integration.id),
                    "enabled": False,
                    "run_as_user_id": None,
                    "status": "off",
                    "reason": None,
                    "reason_code": None,
                    "reason_params": {},
                    "checked_at": None,
                    "objects": [],
                    "feeds": platform_sources.fed_paths(provider, kind),
                }
            )
            # "Runs as" of the source row (#2650).
            run_as_id = item.get("run_as_user_id")
            if run_as_id and run_as_id not in names:
                person = await db.get(User, uuid.UUID(run_as_id))
                names[run_as_id] = (getattr(person, "full_name", None) or person.email) if person else None
            item["run_as_name"] = names.get(run_as_id) if run_as_id else None
            item["integration_name"] = integration.name
            # The platform's web UI host, for the Open in links of its objects (#2583 point 2).
            item["integration_url"] = get_integration_public_url(integration)
            item["integration_connected"] = integration.status == "connected"
            item["label"] = spec.label
            # #2640: the objects the fleets provisioned on the same integration are listed apart, with
            # their owner, once per integration (on its listener row); a source row counts only its own.
            others = platform_sources.fleet_objects(configs, provider, str(integration.id))
            item["objects"] = platform_sources.with_shared_events(item.get("objects") or [], others)
            item["fleet_objects"] = others if kind == "listener" else []
            if provider in legacy_pending:
                item["legacy_pending"] = legacy_pending[provider].get(str(integration.id), 0)
            out.append(item)
    return {"sources": out}


@router.post("/sources/enable")
async def enable_ctem_signal_source(
    body: SignalSourceEnable,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Switch a source on as the run-as user and provision it at once; 400 with the exact reason when it cannot.

    The 400 ``detail`` is ``{code, params, message}`` (``source_status.reason_code``):
    the UI renders the code in the reader's language, ``message`` is the English line.
    """
    _require_xtm_one()
    from app.services import module_run_as
    from app.services.ctem.signals import source_status
    from app.services.ctem.sources import platform_sources

    # #2650: the user chosen in the "Act in <module> as" dialog, checked before any object is made.
    try:
        run_as = await module_run_as.resolve(db, actor=user, raw=body.run_as_user_id, providers=[body.provider])
    except module_run_as.RunAsRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    try:
        row = await platform_sources.enable(
            db,
            provider=body.provider,
            kind=body.kind,
            integration_id=body.integration_id,
            run_as_user_id=run_as,
        )
    except platform_sources.SourceRefusedError as exc:
        await db.commit()
        code, params = source_status.reason_code(str(exc))
        raise HTTPException(status_code=400, detail={"code": code, "params": params, "message": str(exc)}) from exc
    await db.commit()
    return platform_sources.to_dict(row)


@router.post("/sources/{source_id}/disable")
async def disable_ctem_signal_source(
    source_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Switch a source off and remove what it provisioned in the source platform."""
    _require_xtm_one()
    from app.models.ctem_signal_source import CtemSignalSource
    from app.services.ctem.sources import platform_sources

    row = await db.get(CtemSignalSource, source_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Signal source not found")
    await platform_sources.disable(db, row)
    await db.commit()
    return platform_sources.to_dict(row)


@router.post("/sources/legacy-opencti-objects")
async def remove_legacy_opencti_objects(
    dry_run: bool = Query(True, description="List what would be removed without removing it"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Remove legacy OpenCTI objects (#2583 point 4): the Threat response triggers, playbooks and
    notifiers left in OpenCTI, per integration a Signals source is on for; ``dry_run`` (default) lists them.

    A holder whose objects are removed while its Signals source is not connected yet provisions them
    again at its next pass, so no delivery is lost.
    """
    _require_xtm_one()
    from app.services.opencti_trigger_provisioning import legacy_cleanup

    report = await legacy_cleanup(db, dry_run=dry_run)
    await db.commit()
    return {"dry_run": dry_run, "integrations": report}


class WebhookMapping(BaseModel):
    """Where each signal field is read in the posted JSON: dotted paths (``event.id``, ``items.0.name``)."""

    id: str = Field(min_length=1, max_length=200)
    label: str | None = Field(default=None, max_length=200)
    severity: str | None = Field(default=None, max_length=200)


class WebhookSourceCreate(BaseModel):
    """A generic signed webhook source of one trigger path (#2506): created off."""

    trigger_path: TriggerPath
    name: str = Field(min_length=1, max_length=120)
    subject_kind: SubjectKind = "asset"
    mapping: WebhookMapping


class WebhookSourceUpdate(BaseModel):
    """The switch, name or mapping of a webhook source; the fields left out are kept."""

    enabled: bool | None = None
    name: str | None = Field(default=None, min_length=1, max_length=120)
    subject_kind: SubjectKind | None = None
    mapping: WebhookMapping | None = None


async def _webhook_source(db: AsyncSession, source_id: uuid.UUID) -> Any:
    from app.models.ctem_webhook_source import CtemWebhookSource

    row = await db.get(CtemWebhookSource, source_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Webhook source not found")
    return row


def _with_url(item: dict[str, Any]) -> dict[str, Any]:
    item["receiver_url"] = f"{settings.base_url.rstrip('/')}{item['receiver_path']}"
    return item


@router.get("/webhook-sources")
async def list_ctem_webhook_sources(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The generic signed webhook sources of the trigger paths (#2506), never their secrets; every CTEM right (#5130)."""
    _require_xtm_one()
    from app.services.ctem.sources import webhook_sources

    return {"sources": [_with_url(webhook_sources.to_dict(r)) for r in await webhook_sources.list_sources(db)]}


@router.post("/webhook-sources")
async def create_ctem_webhook_source(
    body: WebhookSourceCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Create a webhook source, off; the answer carries its ``secret`` once, never again."""
    _require_xtm_one()
    from app.services.ctem.sources import webhook_sources

    try:
        row, secret = await webhook_sources.create(
            db,
            trigger_path=body.trigger_path,
            name=body.name,
            subject_kind=body.subject_kind,
            mapping=body.mapping.model_dump(),
            created_by=user.id,
        )
    except webhook_sources.WebhookSourceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await db.commit()
    return {**_with_url(webhook_sources.to_dict(row)), "secret": secret}


@router.patch("/webhook-sources/{source_id}")
async def update_ctem_webhook_source(
    source_id: uuid.UUID,
    body: WebhookSourceUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Switch a webhook source on or off, rename it or change its mapping."""
    _require_xtm_one()
    from app.services.ctem.sources import webhook_sources

    row = await _webhook_source(db, source_id)
    try:
        if body.mapping is not None:
            row.mapping = webhook_sources.clean_mapping(body.mapping.model_dump())
        if body.name is not None or body.subject_kind is not None:
            row.name = webhook_sources.check_new(
                row.trigger_path, body.name or row.name, body.subject_kind or row.subject_kind
            )
            row.subject_kind = body.subject_kind or row.subject_kind
    except webhook_sources.WebhookSourceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.enabled is not None:
        row.enabled = body.enabled
    await db.commit()
    return _with_url(webhook_sources.to_dict(row))


@router.post("/webhook-sources/{source_id}/rotate")
async def rotate_ctem_webhook_source(
    source_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """A new secret for the source; the old one is refused from now on. The answer carries it once."""
    _require_xtm_one()
    from app.services.ctem.sources import webhook_sources

    row = await _webhook_source(db, source_id)
    secret = webhook_sources.rotate(row)
    await db.commit()
    return {**_with_url(webhook_sources.to_dict(row)), "secret": secret}


class WebhookSourceTest(BaseModel):
    """A sample of the JSON the tool posts, mapped without recording anything."""

    sample: dict[str, Any] | list[Any]


@router.post("/webhook-sources/{source_id}/test")
async def test_ctem_webhook_source(
    source_id: uuid.UUID,
    body: WebhookSourceTest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """What the source's mapping reads in *sample*: the id, label and severity, or why it reads no id. Records nothing."""
    _require_xtm_one()
    from app.services.ctem.sources import webhook_sources

    row = await _webhook_source(db, source_id)
    try:
        mapped = webhook_sources.map_payload(row.mapping, body.sample)
    except webhook_sources.WebhookSourceError as exc:
        return {"ok": False, "reason": str(exc)}
    return {"ok": True, "id": mapped.external_id, "label": mapped.label, "severity": mapped.severity}


@router.delete("/webhook-sources/{source_id}")
async def delete_ctem_webhook_source(
    source_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Delete a webhook source: its receiver answers 404 from now on; the signals it recorded stay."""
    _require_xtm_one()
    row = await _webhook_source(db, source_id)
    await db.delete(row)
    await db.commit()
    return {"deleted": True}


class SignalRouteIn(BaseModel):
    """One route (#4686): *source_key* feeds *trigger_path* for one integration, or every one (``""``)."""

    trigger_path: TriggerPath
    source_key: str = Field(min_length=3, max_length=140)
    integration_id: str = Field(default="", max_length=64)


class SignalRoutesChange(BaseModel):
    """Routes a person adds or removes in one call."""

    routes: list[SignalRouteIn] = Field(min_length=1, max_length=200)


def _routes_of(body: SignalRoutesChange) -> list[Any]:
    from app.services.ctem.signals.stored_routes import Route

    return [Route(r.trigger_path, r.source_key, r.integration_id) for r in body.routes]


@router.get("/routes")
async def list_ctem_signal_routes(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The explicit signal routes of the organization (#4686), who wrote each and when; every CTEM right (#5130).

    No recording point reads them yet: until the routes take over from the exclusion lists, this
    is the routing being built, not the one in force.
    """
    _require_xtm_one()
    from app.services.ctem.sources import signal_route_store as store

    primary = await get_primary(db)
    if primary is None:
        # No organization context (optional, #5020): no route exists yet.
        return {"routes": []}
    return {"routes": await store.list_rows(db, primary.id)}


@router.post("/routes")
async def add_ctem_signal_routes(
    body: SignalRoutesChange,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Add routes (#4686): each source must be able to feed its path; one refused route writes nothing (422)."""
    _require_xtm_one()
    from app.services.audit import log_audit
    from app.services.ctem.sources import signal_route_store as store

    organization_id = await _organization_id(db)
    try:
        added = await store.add_routes(db, organization_id, _routes_of(body), created_by=str(user.id))
    except store.RouteError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if added:
        await log_audit(
            db,
            user=user,
            action="create",
            entity_type="ctem_signal_route",
            summary=f"Added {len(added)} signal route(s)",
            details={"routes": [[r.trigger_path, r.source_key, r.integration_id] for r in added]},
        )
    await db.commit()
    return {"added": len(added), "routes": await store.list_rows(db, organization_id)}


@router.post("/routes/remove")
async def remove_ctem_signal_routes(
    body: SignalRoutesChange,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Remove routes (#4686); a route that does not exist is not an error."""
    _require_xtm_one()
    from app.services.audit import log_audit
    from app.services.ctem.sources import signal_route_store as store

    organization_id = await _organization_id(db)
    try:
        removed = await store.remove_routes(db, organization_id, _routes_of(body))
    except store.RouteError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if removed:
        await log_audit(
            db,
            user=user,
            action="delete",
            entity_type="ctem_signal_route",
            summary=f"Removed {removed} signal route(s)",
            details={"routes": [[r.trigger_path, r.source_key, r.integration_id] for r in body.routes]},
        )
    await db.commit()
    return {"removed": removed, "routes": await store.list_rows(db, organization_id)}


class SourceUseIn(BaseModel):
    """Use one source on one trigger path, or take it off (#6987)."""

    trigger_path: TriggerPath
    source_key: str = Field(min_length=3, max_length=140)
    used: bool


@router.post("/routes/use")
async def set_ctem_signal_source_use(
    body: SourceUseIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Use a source on a path or take it off (#6987); ``used`` is the state read back after the write.

    422 when the source cannot feed the path or has no connected integration, 409 when the
    organization profile was saved at the same time.
    """
    _require_xtm_one()
    from app.services.audit import log_audit
    from app.services.ctem.sources import signal_path_use as path_use
    from app.services.organization.profile import StaleRevisionError

    organization_id = await _organization_id(db)
    try:
        result = await path_use.set_source_use(
            db, organization_id, body.trigger_path, body.source_key, body.used, author_user_id=user.id
        )
    except path_use.SourceUseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except StaleRevisionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if result.added_sources:
        await _audit_sources(
            db, user, "create", f"Added {len(result.added_sources)} signal source(s)", result.added_sources
        )
    changed = result.added_routes or result.removed_routes
    if changed:
        await log_audit(
            db,
            user=user,
            action="create" if result.added_routes else "delete",
            entity_type="ctem_signal_route",
            summary=f"{'Added' if result.added_routes else 'Removed'} {len(changed)} signal route(s)",
            details={"routes": [[r.trigger_path, r.source_key, r.integration_id] for r in changed]},
        )
    await db.commit()
    return {"trigger_path": body.trigger_path, "source_key": body.source_key, "used": result.used}


class AddedSourceIn(BaseModel):
    """One added source (#4686): an integration of *provider*, ``oauth_default``, a webhook source id, or ``""``."""

    provider: str = Field(min_length=1, max_length=40)
    integration_id: str = Field(default="", max_length=64)


class AddedSourcesChange(BaseModel):
    """Sources a person adds, pauses, resumes or removes in one call."""

    sources: list[AddedSourceIn] = Field(min_length=1, max_length=200)


def _refs_of(body: AddedSourcesChange) -> list[Any]:
    from app.services.ctem.signals.stored_routes import SourceRef

    return [SourceRef(s.provider, s.integration_id) for s in body.sources]


@router.get("/added-sources/catalog")
async def ctem_added_source_catalog(
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The providers that produce signals (#4686): their sources and the paths each can feed; every CTEM right (#5130)."""
    _require_xtm_one()
    from app.services.ctem.sources import added_sources as added

    return {"providers": added.catalog()}


@router.get("/added-sources")
async def list_ctem_added_sources(
    q: str = Query(default="", max_length=200),
    provider: list[str] = Query(default=[], max_length=50),
    integration_id: str = Query(default="", max_length=200),
    paused: bool | None = None,
    state: list[str] = Query(default=[], max_length=7),
    kind: list[str] = Query(default=[], max_length=30),
    sort: str = Query(default="name:asc", max_length=20),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One page of the signal sources a person added (#4686), searched, filtered and sorted on the server.

    Every CTEM right reads it (#5130); adding, pausing, resuming and removing stay administrator routes.

    ``provider`` may repeat (the Provider filter is multi-select); ``integration_id`` with one ``provider``
    reads one source (its page). Each row carries the paths it feeds, its
    computed ``state`` (``state`` filters on it: reading, paused,
    error, not_connected, pass_not_set_up, no_organization, unrouted), what it ``produces`` and its ``inventory``
    items, each on or off, a signal item with its own 30-day count (``kinds``: their keys, ``kind`` filters on
    them), its open findings of 30 days and its last sighting. ``signals_unread`` true: the signals were not read
    in time, every count of them is null. ``sort`` is ``key:asc|desc`` (name, kinds, paths, findings,
    last_seen, state, created).
    """
    _require_xtm_one()
    from app.services.ctem.sources import added_sources as added

    primary = await get_primary(db)
    if primary is None:
        # No organization context (optional, #5020): no source was added yet.
        return {"total": 0, "offset": offset, "limit": limit, "sources": []}
    # #5598: each row's signals, with the visibility of the signals list (a caller who reads no signal sees none).
    try:
        reader = await ctem_access.signal_reader(db, user)
        with_signals = True
    except PermissionError:
        reader, with_signals = None, False
    from app.services.exposure_findings import IntakeCountsUnavailableError

    try:
        return await added.list_sources(
            db,
            primary.id,
            q=q,
            providers=[p[:40] for p in provider],
            integration_id=integration_id,
            paused=paused,
            states=[s for s in state if s in added.SOURCE_STATES],
            kinds=kind,
            sort=sort,
            offset=offset,
            limit=limit,
            signals_reader=reader,
            with_signals=with_signals,
        )
    except IntakeCountsUnavailableError as exc:
        # #6303: the findings column timed out: an error state, never every source at zero findings.
        raise HTTPException(status_code=503, detail={"code": exc.code, "message": str(exc)}) from None


async def _audit_sources(db: AsyncSession, user: User, action: str, summary: str, refs: list[Any]) -> None:
    from app.services.audit import log_audit

    await log_audit(
        db,
        user=user,
        action=action,
        entity_type="ctem_added_source",
        summary=summary,
        details={"sources": [[r.provider, r.integration_id] for r in refs]},
    )


@router.post("/added-sources")
async def add_ctem_added_sources(
    body: AddedSourcesChange,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Add signal sources (#4686): each must be an integration of a provider that produces signals; one refused
    source writes nothing (422). Adding one twice is not an error: ``sources`` names the ones this call added,
    so the caller routes those only and never writes back a path taken off a source already there (#6853)."""
    _require_xtm_one()
    from app.services.ctem.sources import added_sources as added

    try:
        new = await added.add_sources(db, await _organization_id(db), _refs_of(body), created_by=str(user.id))
    except added.AddedSourceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if new:
        await _audit_sources(db, user, "create", f"Added {len(new)} signal source(s)", new)
    await db.commit()
    return {
        "added": len(new),
        "sources": [{"provider": r.provider, "integration_id": r.integration_id} for r in new],
    }


async def _pause(body: AddedSourcesChange, db: AsyncSession, user: User, paused: bool) -> dict[str, Any]:
    from app.services.ctem.sources import added_sources as added

    refs = _refs_of(body)
    try:
        changed = await added.set_paused(db, await _organization_id(db), refs, paused)
    except added.AddedSourceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if changed:
        verb = "Paused" if paused else "Resumed"
        await _audit_sources(db, user, "update", f"{verb} {changed} signal source(s)", refs)
    await db.commit()
    return {"changed": changed}


@router.post("/added-sources/pause")
async def pause_ctem_added_sources(
    body: AddedSourcesChange,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Pause signal sources (#4686): intake off, their routes and destinations kept."""
    _require_xtm_one()
    return await _pause(body, db, user, True)


@router.post("/added-sources/resume")
async def resume_ctem_added_sources(
    body: AddedSourcesChange,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Resume paused signal sources (#4686)."""
    _require_xtm_one()
    return await _pause(body, db, user, False)


@router.post("/added-sources/remove")
async def remove_ctem_added_sources(
    body: AddedSourcesChange,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Remove signal sources and the routes that name them (#4686); a source not added is not an error."""
    _require_xtm_one()
    from app.services.ctem.sources import added_sources as added

    refs = _refs_of(body)
    try:
        out = await added.remove_sources(db, await _organization_id(db), refs)
    except added.AddedSourceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if out["sources"] or out["routes"]:
        await _audit_sources(
            db, user, "delete", f"Removed {out['sources']} signal source(s) and {out['routes']} route(s)", refs
        )
    await db.commit()
    return {"removed": out["sources"], "routes_removed": out["routes"]}


@router.get("")
async def list_ctem_signals(
    state: SignalListFilter | None = Query(default=None),
    trigger_path: list[TriggerPath] | None = Query(default=None),
    lens: Lens | None = Query(default=None),
    case_id: uuid.UUID | None = Query(default=None),
    source_provider: list[str] | None = Query(default=None),
    since: datetime | None = Query(default=None),
    recorded_since: datetime | None = Query(
        default=None, description="Keep the signals created at or after it (#4492)"
    ),
    q: str | None = Query(default=None, max_length=signals.MAX_SEARCH_CHARS),
    sort: Literal[signals.SIGNAL_SORTS] | None = Query(default=None),  # type: ignore[valid-type]
    direction: Literal["asc", "desc"] | None = Query(default=None),
    facets: bool = Query(default=False, description="Also answer the Filters panel's counts (#3158)"),
    view: Literal["full", "row"] = Query(
        default="full", description="row: the compact list shape, no decision record or evidence body (#3158)"
    ),
    limit: int = Query(default=50, ge=1, le=signals.MAX_PAGE),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One page of signals, newest sighting first, with the total and the counts by state.

    ``trigger_path`` and ``source_provider`` take several values (repeat the parameter, #3158);
    ``since`` keeps the signals last seen at or after it (#1782); ``q`` searches the subject, the
    source and the type; ``sort`` and ``direction`` order the page. ``view=row`` answers the
    compact row (:func:`ctem_signals.to_row_dict`, about 1 KB instead of up to 75 KB: the decision
    record is read by id). ``facets=true`` adds
    ``facets`` (:func:`ctem_signals.signal_facets`): the counts per trigger path, source and state
    the Signals table's Filters panel and state tabs draw, complete whatever the page.
    ``state`` also takes a home funnel stage view (``in_scope``, ``validated``: several counted
    states at once) and ``recorded_since`` keeps the signals created at or after it, so each
    home figure opens the rows it counts (#4492).
    """
    _require_xtm_one()
    if source_provider and any(len(p) > 40 for p in source_provider):
        raise HTTPException(status_code=422, detail="source_provider takes at most 40 characters")
    primary = await get_primary(db)
    if primary is None:
        zeros = {s: 0 for s in signals.SIGNAL_FILTER_STATES}
        empty: dict[str, Any] = {"total": 0, "counts": zeros, "signals": []}
        if facets:
            empty["facets"] = {"trigger_path": {}, "source": {}, "state": dict(zeros)}
        return empty
    reader = await _reader(db, user)
    since = since if since is None or since.tzinfo else since.replace(tzinfo=UTC)
    if recorded_since is not None and recorded_since.tzinfo is None:
        recorded_since = recorded_since.replace(tzinfo=UTC)
    rows, total, counts = await signals.list_signals(
        db,
        organization_id=primary.id,
        recorded_by=reader,
        state=state,
        trigger_path=list(trigger_path or []),
        lens=lens,
        case_id=case_id,
        source_provider=list(source_provider or []),
        since=since,
        q=q,
        sort=sort,
        direction=direction,
        limit=limit,
        offset=offset,
        compact=view == "row",
        recorded_since=recorded_since,
    )
    shaped = rows if view == "row" else [signals.to_dict(r) for r in rows]
    out: dict[str, Any] = {"total": total, "counts": counts, "signals": shaped}
    # #6237: the signals waiting for an OpenCTI read, said once for the page (never per row).
    out["opencti_wait"] = await signals.opencti_wait(db, organization_id=primary.id)
    if facets:
        out["facets"] = await signals.signal_facets(
            db,
            organization_id=primary.id,
            recorded_by=reader,
            state=state,
            trigger_path=list(trigger_path or []),
            source_provider=list(source_provider or []),
            q=q,
            lens=lens,
            case_id=case_id,
            since=since,
            recorded_since=recorded_since,
        )
    return out


@router.post("")
async def record_ctem_signal(
    body: SignalCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Record one signal for the caller; the same dedupe key again moves ``last_seen_at``.

    A CTEM decide right (or an administrator) only (#2441): a view right is read only.
    """
    _require_xtm_one()
    reason = await ctem_access.refusal(db, user, write=True)
    if reason is not None:
        raise HTTPException(status_code=403, detail=reason)
    organization_id = await _organization_id(db)
    try:
        row, created = await signal_record.record_signal(
            db,
            organization_id=organization_id,
            signal=signals.SignalInput(
                trigger_path=body.trigger_path,
                lens=body.lens or "",
                source_provider=body.source.provider,
                source_external_id=body.source.external_id,
                subject_kind=body.subject.kind,
                subject_ref=body.subject.ref,
                subject_label=body.subject.label,
                observed_at=body.observed_at,
                evidence=body.evidence,
                dedupe_key=body.dedupe_key,
            ),
            recorded_via="api",
            recorded_by=str(user.id),
        )
    except signals.SignalIntakePausedError as exc:
        # #2820: a short, retryable pause, not a bad body: 503 with Retry-After and the machine code.
        raise HTTPException(
            status_code=503,
            # #2821: kept true means the platform records it once intake reopens; the caller need not retry.
            detail={"code": exc.code, "retry_after": exc.retry_after, "kept": exc.kept, "message": str(exc)},
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc
    except signals.SignalError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    pending = await signal_admission.evaluate_after_record(db, row, created=created)
    await db.commit()
    await case_publish.publish_pending(pending)
    await publish_signal_update(db, row)
    return {"created": created, "signal": signals.to_dict(row)}


class SignalEvaluatePage(BaseModel):
    """One page of the evaluation of the open signals (#2882); every field optional."""

    #: One gated state alone (a held-signal recheck: ``watchlist``); every gated state when left out.
    state: Literal[scope_gate.GATED_STATES] | None = None  # type: ignore[valid-type]
    #: Rows per call, oldest id first; the answer's ``next_cursor`` continues the selection.
    limit: int = Field(default=scope_gate.TRIAGE_PAGE, ge=1, le=scope_gate.MAX_BULK)
    cursor: uuid.UUID | None = None


@router.post("/evaluate")
async def evaluate_ctem_signals(
    body: SignalEvaluatePage | None = None,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Run the reconcile and scope gate again on the open signals (after a policy change), one page per call.

    #2882: each call decides at most ``limit`` rows after ``cursor`` within a deadline, commits
    them and answers ``evaluated``, ``counts``, ``deferred``, ``undecided`` with ``undecided_ids`` (#7021:
    left as they were, still owed), ``total``, ``next_cursor`` and ``truncated``; the caller posts
    again with ``next_cursor`` until it is null.
    """
    _require_xtm_one()
    page = body or SignalEvaluatePage()
    pending = pending_events.PendingEvents()
    answer = await scope_gate.evaluate_open(
        db,
        organization_id=await _organization_id(db),
        user_id=admin.id,
        events=pending,
        state=page.state,
        limit=page.limit,
        cursor=str(page.cursor) if page.cursor else None,
    )
    await db.commit()
    await case_publish.publish_pending(pending)  # ctem_signal.triaged per changed verdict (#1409)
    return answer


@router.get("/vulnerability-policy/preview")
async def preview_ctem_vulnerability_policy(
    limit: int | None = Query(default=None, ge=1, le=scope_gate.MAX_BULK),
    cursor: uuid.UUID | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """#4125: what the vulnerability policy of the gate would do to the open vulnerability cases, written nothing.

    The dry run of the backfill: the open ``code_flaw`` and ``new_vulnerability`` cases whose every
    signal the gate of today no longer opens a case on, counted by outcome, reason and repository,
    one page per call (``next_cursor`` continues). No signal and no case is moved.
    """
    _require_xtm_one()
    from app.services.ctem.repairs import scope_gate_backfill as backfill

    return await backfill.preview(
        db,
        organization_id=await _organization_id(db),
        user_id=admin.id,
        limit=limit,
        cursor=str(cursor) if cursor else None,
    )


@router.post("/vulnerability-policy/apply")
async def apply_ctem_vulnerability_policy(
    limit: int | None = Query(default=None, ge=1, le=200),
    cursor: uuid.UUID | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """#4444: the write side of the preview: re-decide the open vulnerability cases opened before #4125.

    A ``new`` / ``analyzing`` / ``waiting_decision`` case whose every signal today's vulnerability
    policy keeps out resolves ``not_relevant`` with each signal's new decision, a validation plan ended
    with a history note (#4466); one whose gate waits for a person gets the close proposed in its
    history. Answers ``re_decided``, ``close_proposed``, ``unchanged``, ``errors``,
    ``validation_plans_ended`` and ``next_cursor``, one page per call within 60 s.
    """
    _require_xtm_one()
    from app.services.ctem.repairs import scope_gate_backfill as backfill

    try:
        answer = await backfill.apply(
            db,
            organization_id=await _organization_id(db),
            user_id=admin.id,
            actor=str(admin.id),
            limit=limit,
            cursor=str(cursor) if cursor else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    pending = answer.pop("pending", None)
    await db.commit()
    await case_publish.publish_pending(pending)
    return answer


class SignalPurge(BaseModel):
    """Start the purge of every signal (#2528): the typed confirmation word, and whether to resync after it."""

    confirm: str = Field(max_length=40)
    #: Resync the signals from their sources after the purge (default off).
    resync: bool = False
    #: The resync read window per route in days (#2578); a route left out takes its default,
    #: ``null`` on an inside-state route is no age limit. Validated by the server.
    resync_windows: dict[str, int | None] | None = None
    #: Per resync route or pass (#2745): ``{enabled, window, unit}``, each optional. ``enabled``
    #: false leaves it out of the resync (not queried at all); ``unit`` is ``days`` (default) or
    #: ``hours``. Overlaid on ``resync_windows``; validated by the server.
    resync_sources: dict[str, dict[str, Any]] | None = None
    #: ``keep`` (default) leaves the OpenCTI and OpenAEV objects the purged cases created;
    #: ``remove`` deletes those nobody changed since (#2857).
    module_artifacts: Literal["keep", "remove"] = "keep"
    #: True (default): the signals whose provider is `manual` (#2971), which no route reads again, are
    #: recorded again through the normal intake once the delete is over (#2880).
    keep_manual: bool = True


@router.get("/purge")
async def get_ctem_signal_purge(
    response: Response,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """What a purge would delete now (``{signals, cases}``), the module artifacts a ``remove`` purge
    would consider per module (#2857), the confirmation word, the resync routes with their default
    windows (#2578), and the running or last job. The ``Server-Timing`` header names the time of
    each read (#3164)."""
    _require_xtm_one()
    from app.services.ctem.reporting import cases_view as view_of
    from app.services.ctem.scheduling import signal_purge as purge
    from app.services.ctem.scheduling import signal_resync as resync

    phases = view_of.start_timing()
    async with view_of.timed("job"):
        job = await purge.read_status()
    async with view_of.timed("counts"):
        counts = await purge.counts(db)
    async with view_of.timed("artifacts"):
        artifact_counts = await purge.read_artifact_counts(db)
    response.headers["Server-Timing"] = view_of.server_timing(phases)
    return {
        "counts": counts,
        "artifact_counts": artifact_counts,
        "confirm_word": purge.CONFIRM_WORD,
        "resync_routes": resync.describe_windows(),
        "resync_max_days": resync.MAX_WINDOW_DAYS,
        "resync_units": list(resync.UNITS),
        "job": job,
        # #3058: whether the last job's cut resync can be resumed, and on which routes.
        "resume": purge.resume_view(job),
    }


@router.post("/purge", status_code=202)
async def purge_ctem_signals(
    body: SignalPurge,
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Purge every signal and the cases they opened or joined, administrators only (#2528).

    One job at a time, in the background: intake paused, cases then signals deleted
    in batches with the raised-key state of the passes, an optional resync, intake
    resumed whatever happened. 422 without the confirmation word, 409 while a job runs.
    Answers the job's first status; ``GET /purge`` follows it.
    """
    _require_xtm_one()
    from app.services.ctem.scheduling import signal_purge as purge

    if body.confirm.strip() != purge.CONFIRM_WORD:
        raise HTTPException(status_code=422, detail=f"Type {purge.CONFIRM_WORD} to confirm the purge")
    from app.services.ctem.scheduling import signal_resync as ctem_signal_resync

    windows: dict[str, int | None] | None = None
    planned: dict[str, Any] = {}
    try:
        if body.resync and body.resync_sources is not None:
            planned = ctem_signal_resync.plan(body.resync_windows, body.resync_sources)
            windows = planned["windows"]
        elif body.resync:
            windows = ctem_signal_resync.validate_windows(body.resync_windows)
    except ctem_signal_resync.WindowError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        job = await purge.start(
            admin,
            resync=body.resync,
            windows=windows,
            spans=planned.get("spans"),
            skip=planned.get("skip"),
            module_artifacts=body.module_artifacts,
            keep_manual=body.keep_manual,
        )
    except purge.PurgeBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"job": job}


class SignalResyncResume(BaseModel):
    """Resume the cut resync of the last purge job (#3058): its id and the typed confirmation word."""

    job_id: str = Field(max_length=64)
    confirm: str = Field(max_length=40)


@router.post("/purge/resume-resync", status_code=202)
async def resume_ctem_signal_resync(
    body: SignalResyncResume,
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Run again only the resync step of the last failed purge job, on the routes it did not finish (#3058).

    Administrators only. Deletes nothing: the routes already in ``counts.paths`` are skipped.
    422 without the confirmation word, 409 when the job cannot be resumed (a job runs, the last
    job is done or had no resync, another job id). Answers the job's status; ``GET /purge`` follows it.
    """
    _require_xtm_one()
    from app.services.ctem.scheduling import signal_purge as purge

    if body.confirm.strip() != purge.RESUME_CONFIRM_WORD:
        raise HTTPException(status_code=422, detail=f"Type {purge.RESUME_CONFIRM_WORD} to confirm the resume")
    try:
        job = await purge.resume_resync(admin, body.job_id)
    except purge.ResumeRefusedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"job": job}


class SignalRoutesResync(BaseModel):
    """Resync chosen routes with no purge (#3217): the routes, their windows, the typed confirmation word."""

    confirm: str = Field(max_length=40)
    #: ``route_keys`` entries (``resync_routes`` of ``GET /purge``); every other route and pass is left out.
    routes: list[str] = Field(min_length=1, max_length=32)
    #: Per chosen route: ``{window, unit}`` as the purge dialog's ``resync_sources``; a route left out takes its default.
    sources: dict[str, dict[str, Any]] | None = None


@router.post("/resync", status_code=202)
async def resync_ctem_signal_routes(
    body: SignalRoutesResync,
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Replay chosen routes now, deleting nothing (#3217), administrators only.

    Each replayed entity is a sighting of its known signal (same dedupe key): evidence merged,
    label refreshed, ``to_validate`` and ``watchlist`` rows decided again. 422 without the word or on
    an unknown route or window, 409 while a purge or a resync runs. ``GET /purge`` follows the job.
    """
    _require_xtm_one()
    from app.services.ctem.scheduling import signal_purge as purge
    from app.services.ctem.scheduling import signal_resync as ctem_signal_resync

    if body.confirm.strip() != purge.RESYNC_CONFIRM_WORD:
        raise HTTPException(status_code=422, detail=f"Type {purge.RESYNC_CONFIRM_WORD} to confirm the resync")
    try:
        planned = purge.routes_plan(body.routes, body.sources)
    except ctem_signal_resync.WindowError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        job = await purge.start_routes_resync(admin, planned)
    except purge.ResyncRefusedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"job": job}


class SignalPurgeLockClear(BaseModel):
    """Clear the lock a dead purge job left behind (#3140): the typed confirmation word."""

    confirm: str = Field(max_length=40)


@router.post("/purge/clear-lock")
async def clear_ctem_signal_purge_lock(
    body: SignalPurgeLockClear,
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Remove the job lock and intake pause of a dead purge job, administrators only (#3140).

    422 without the confirmation word, 409 while a live job holds the lock (a liveness key, or an
    older build's job whose status still moves). Answers ``{lock, pause, job}``; the job reads
    interrupted and, when its resync was cut, resumable.
    """
    _require_xtm_one()
    from app.services.ctem.scheduling import signal_purge as purge

    if body.confirm.strip() != purge.CLEAR_LOCK_CONFIRM_WORD:
        raise HTTPException(status_code=422, detail=f"Type {purge.CLEAR_LOCK_CONFIRM_WORD} to clear the lock")
    try:
        answer = await purge.clear_dead_lock(admin)
    except purge.ClearLockRefusedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {**answer, "resume": purge.resume_view(answer.get("job"))}


@router.get("/attack-surface/passes")
async def list_attack_surface_passes(
    limit: int = Query(default=10, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """The latest attack surface passes of the outside lens (#1498), newest first (administrators).

    Each pass names its providers, what each read covered (pages, records,
    truncated) per owned domain or range, the hosts observed and the signals per
    path, including a pass that found nothing. No pass at all answers ``why_empty``.
    """
    _require_xtm_one()
    from app.services.ctem.surface import attack_surface as surface

    primary = await get_primary(db)
    if primary is None:
        # No organization context (optional, #5020): no scope, so no pass ran.
        return {"passes": [], "why_empty": NO_ORGANIZATION_SURFACE_REASON}
    organization_id = primary.id
    rows = await surface.list_passes(db, organization_id, limit=limit)
    answer: dict[str, Any] = {"passes": [surface.pass_to_dict(r) for r in rows]}
    if not rows:
        answer["why_empty"] = await surface.why_no_pass(db, organization_id)
    return answer


class SurfaceRepair(BaseModel):
    #: ``true`` (default) answers what the repair would discard and writes nothing.
    dry_run: bool = True


@router.post("/attack-surface/repair-new-hosts")
async def repair_attack_surface_new_hosts(
    body: SurfaceRepair,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Discard the path 7 new-host signals raised without a complete previous read (#1498).

    One-off repair, administrators: the hosts stay in the baseline; a signal
    that opened a case is left to the case step. ``dry_run`` answers the hosts.
    """
    _require_xtm_one()
    from app.services.ctem.surface import attack_surface as surface

    result = await surface.repair_partial_read_new_hosts(db, await _organization_id(db), dry_run=body.dry_run)
    # A dry run writes nothing, so the commit is a no-op there; committing on every path
    # keeps the writes visible before the response is sent.
    await db.commit()
    return result


class RepositoryScopeRepair(BaseModel):
    #: ``true`` (default) reads GitHub and counts the signals the repair would discard; writes nothing.
    dry_run: bool = True


@router.post("/repair-repository-scope")
async def repair_ctem_repository_scope(
    body: RepositoryScopeRepair,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Decide again the waiting GitHub signals of fork and archived repositories (#4205).

    One-off repair, administrators: each repository the waiting ``subject_unresolved`` GitHub
    signals name is read once with the administrator's GitHub credential; a fork or archived
    one the GitHub assets sync leaves out has its signals discarded ``repository_not_imported``.
    ``dry_run`` (default) answers the counts and writes nothing.
    """
    _require_xtm_one()
    from app.core.database import async_session
    from app.services.ctem.repairs import repository_scope_repair as repair

    result = await repair.run_repair(db, async_session, await _organization_id(db), admin.id, dry_run=body.dry_run)
    # A dry run writes nothing, so the commit is a no-op there.
    await db.commit()
    return result


@router.get("/signal-inbox/dead-letters")
async def list_ctem_signal_inbox_dead_letters(
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """The signal source deliveries past an attempt cap, newest first, and their count (#4280).

    Administrators, read only: a delivery the drain could not record within its caps is kept here,
    out of the drain, never deleted (OpenCTI never resends a webhook).
    """
    _require_xtm_one()
    from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

    return await ctem_signal_inbox.dead_letters(db, limit=limit)


class DeadLetterReplay(BaseModel):
    #: The dead-lettered deliveries to put back in the drain; empty: every one.
    ids: list[uuid.UUID] = []
    #: ``true`` (default) answers how many would be replayed and writes nothing.
    dry_run: bool = True


@router.post("/signal-inbox/dead-letters/replay")
async def replay_ctem_signal_inbox_dead_letters(
    body: DeadLetterReplay,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Put dead-lettered deliveries back in the signal inbox drain, attempts at zero (#4280).

    Administrators, ``dry_run`` by default: the answer counts the rows the replay takes.
    """
    _require_xtm_one()
    from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

    ids = list(body.ids) or None
    if body.dry_run:
        # The replay's own filter: an id that is not dead-lettered, unknown or repeated is not counted.
        return {"dry_run": True, "replayable": await ctem_signal_inbox.count_dead_letters(db, ids)}
    replayed = await ctem_signal_inbox.replay_dead_letters(db, ids)
    await db.commit()
    # The gauge follows the replay at once, not at the drain's next recount.
    ctem_signal_inbox.DEAD_LETTER_GAUGE.set(await ctem_signal_inbox.count_dead_letters(db))
    return {"dry_run": False, "replayed": replayed}


class SurfaceRollback(BaseModel):
    #: ``true`` (default) answers what the rollback would discard and close, and writes nothing.
    dry_run: bool = True
    #: The pass to roll back (its ``at``); empty: the latest pass that added a provider.
    pass_at: datetime | None = None


@router.post("/attack-surface/rollback-provider-added")
async def rollback_attack_surface_provider_added(
    body: SurfaceRollback,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Roll back the drift and new-exposure signals of a pass that added a provider (#3950).

    Administrators, ``dry_run`` by default: the signals are discarded, the cases they opened
    closed as not relevant with their pending gates cancelled; the baseline is kept.
    """
    _require_xtm_one()
    from app.services.ctem.surface import attack_surface as surface

    result = await surface.rollback_provider_added_pass(
        db, await _organization_id(db), pass_at=body.pass_at, dry_run=body.dry_run
    )
    await db.commit()
    pending = result.pop("pending", None)
    if pending is not None:
        await case_publish.publish_pending(pending)
    return result


@router.post("/attack-surface/repair-rolled-back-case-opened")
async def repair_attack_surface_rolled_back_case_opened(
    body: SurfaceRepair,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Discard the rolled-back signals still ``case_opened`` on a closed case (#4204).

    One-off repair, administrators, ``dry_run`` by default: the signals a provider-added
    rollback left in ``case_opened`` move to ``discarded``, their ``case_id`` kept.
    """
    _require_xtm_one()
    from app.services.ctem.surface import attack_surface as surface

    result = await surface.repair_rolled_back_case_opened(db, await _organization_id(db), dry_run=body.dry_run)
    # A dry run writes nothing, so the commit is a no-op there; committing on every path
    # keeps the writes visible before the response is sent.
    await db.commit()
    return result


@router.post("/attack-surface/release-pass-held")
async def release_attack_surface_pass_held(
    body: SurfaceRepair,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Send the drift and new-exposure signals the per-pass cap held to the gate (#3950).

    Administrators, ``dry_run`` by default: each held signal goes back to ``new`` for the
    scheduled drain; confirmed ones open their cases through the paced opener.
    """
    _require_xtm_one()
    from app.services.ctem.surface import attack_surface as surface

    result = await surface.release_pass_held(db, await _organization_id(db), dry_run=body.dry_run)
    await db.commit()
    return result


@router.post("/attack-surface/reraise-baseline")
async def reraise_attack_surface_baseline(
    body: SurfaceRepair,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Raise as a drift every undeclared, in-scope baseline host the latest pass saw (#2969).

    One-off repair, administrators: a host that joined the baseline silently (withheld, or
    whose signal an older purge deleted) comes back dated now. ``dry_run`` answers the hosts.
    """
    _require_xtm_one()
    from app.services.ctem.surface import attack_surface as surface

    result = await surface.reraise_baseline(db, await _organization_id(db), dry_run=body.dry_run)
    await db.commit()
    pending = result.pop("pending", None)
    if pending is not None:
        await case_publish.publish_pending(pending)
    return result


class DependabotRename(BaseModel):
    #: ``true`` (default) answers what the rename would change and writes nothing.
    dry_run: bool = True


@router.post("/dependabot/rename")
async def rename_dependabot_signals(
    body: DependabotRename,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Name the Dependabot signals recorded by package alone as advisory, package and repository (#3530).

    One-off repair, administrators, never run at startup: only the signal's name changes; its
    reference, state, case and dates stay. Idempotent. ``dry_run`` answers the count and a sample.
    """
    _require_xtm_one()
    from app.services.ctem.signals.signal_listeners import rename_dependabot_signals as rename

    result = await rename(db, await _organization_id(db), dry_run=body.dry_run)
    await db.commit()
    return result


class OpenaevFindingRelabel(BaseModel):
    #: ``true`` (default) counts the signals to read again and writes nothing.
    dry_run: bool = True
    #: The ``next_cursor`` of the previous apply page.
    cursor: str | None = None


@router.post("/openaev/finding-labels")
async def relabel_openaev_finding_signals(
    body: OpenaevFindingRelabel,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Read again the OpenAEV finding signals labelled with OpenAEV's line and decide them again (#4292).

    One-off repair, administrators, never run at startup: each finding is read from OpenAEV,
    its label and facts written as the live path writes them, then the scope gate decides it
    again. Idempotent. ``dry_run`` answers the counts and a sample; an apply is one page per
    call, resumed with ``cursor``.
    """
    _require_xtm_one()
    from app.services.ctem.repairs.openaev_finding_relabel import relabel_openaev_finding_signals as relabel

    pending = pending_events.PendingEvents()
    try:
        result = await relabel(
            db,
            await _organization_id(db),
            dry_run=body.dry_run,
            evaluator_id=admin.id,
            cursor=body.cursor,
            events=pending,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await db.commit()
    await case_publish.publish_pending(pending)
    return result


class OpenaevAssetRedecide(BaseModel):
    #: ``true`` (default) reads OpenAEV and answers the counts; nothing is written.
    dry_run: bool = True
    cursor: str | None = Field(default=None, max_length=64)
    limit: int | None = Field(default=None, ge=1, le=200)


@router.post("/openaev/asset-created/redecide")
async def redecide_openaev_asset_created(
    body: OpenaevAssetRedecide,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Decide the stored OpenAEV ``asset_created`` signals again under the exposure rule (#4307).

    One-off repair, administrators, never run at startup, ``dry_run`` by default: an exposed asset
    is relabelled from what was observed, an unexposed one holding no case is discarded
    ``not_surface_drift``, an unexposed case member is flagged for the case re-scope (no close
    here). ``next_cursor`` continues.
    """
    _require_xtm_one()
    from app.services.ctem.repairs.openaev_asset_redecide import redecide

    try:
        result = await redecide(
            db, organization_id=await _organization_id(db), dry_run=body.dry_run, cursor=body.cursor, limit=body.limit
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Committed before the answer on both paths: the dry run has already rolled back, so its
    # commit writes nothing; the apply path's writes are durable before the client reads them.
    await db.commit()
    return result


@router.post("/{signal_id}/evaluate")
async def evaluate_ctem_signal(
    signal_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Run the reconcile and scope gate again on one signal, OpenCRQ risk scenarios read with its
    recorder's rights (a system signal: the administrator's, #933); 409 once it opened a case, 503 with
    nothing changed when the device's other signals were not all read in time (#7021)."""
    _require_xtm_one()
    row = await signals.get_signal(db, signal_id, organization_id=await _organization_id(db), recorded_by=None)
    if row is None:
        raise HTTPException(status_code=404, detail="No such signal")
    pending = pending_events.PendingEvents()
    try:
        decision = await scope_gate.evaluate_one(db, row, evaluator_id=admin.id, events=pending)
    except scope_gate.RelatedReadUnfinishedError as exc:
        await db.rollback()
        raise HTTPException(status_code=503, detail=scope_gate.RELATED_UNREAD_NOTE) from exc
    if decision is None:
        raise HTTPException(status_code=409, detail="This signal opened a case: the case step owns it now")
    await db.commit()
    await case_publish.publish_pending(pending)  # ctem_signal.triaged when the verdict changed (#1409)
    return signals.to_dict(row)


class TriageFilter(BaseModel):
    """Every signal the caller sees in one state (and trigger path), as the Signals page filters them."""

    state: SignalState | None = None
    trigger_path: TriggerPath | None = None


class SignalTriage(BaseModel):
    """Dismiss, restore or re-check signals (#1505): by id, or every signal a filter matches."""

    action: Literal[scope_gate.TRIAGE_ACTIONS]  # type: ignore[valid-type]
    ids: list[uuid.UUID] = Field(default_factory=list, max_length=scope_gate.MAX_BULK)
    filter: TriageFilter | None = None
    #: Run the same selection and decisions, answer each signal's outcome, write nothing (#2341).
    dry_run: bool = False
    #: #2838: rows per call, oldest id first; the answer's ``next_cursor`` continues the selection.
    #: The Signals page posts once per action, so the default stays the former cap; the deadline bounds it.
    limit: int = Field(default=scope_gate.MAX_BULK, ge=1, le=scope_gate.MAX_BULK)
    cursor: uuid.UUID | None = None


@router.post("/triage")
async def triage_ctem_signals(
    body: SignalTriage,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Dismiss, restore or re-check the signals the caller may read (#1505), one page per call (#2838).

    Anyone who reads signals triages the ones they read (an administrator: the
    organization's). A signal that opened a case is skipped. A confirmed signal
    opens its case at the next sweep, so a bulk re-check never floods cases.
    Each call decides at most ``limit`` rows after ``cursor`` within a deadline and
    answers ``total``, ``next_cursor`` and ``truncated``: a large selection is
    walked page by page, never cut silently.
    """
    _require_xtm_one()
    if bool(body.ids) == (body.filter is not None):
        raise HTTPException(status_code=422, detail="Give either ids or a filter")
    organization_id = await _organization_id(db)
    actor = (getattr(user, "name", None) or getattr(user, "email", None) or str(user.id))[:200]
    answer = await scope_gate.triage_page(
        db,
        organization_id=organization_id,
        recorded_by=await _writer(db, user),
        action=body.action,
        actor=actor,
        evaluator_id=user.id,
        ids=body.ids or None,
        state=body.filter.state if body.filter else None,
        trigger_path=body.filter.trigger_path if body.filter else None,
        limit=body.limit,
        cursor=str(body.cursor) if body.cursor else None,
        dry_run=body.dry_run,
    )
    if body.dry_run:
        await db.rollback()
    else:
        await db.commit()
    return answer


class SignalInventoryAdd(BaseModel):
    """Add the subjects of unmatched signals to the inventory (#1505): by id, or every signal a filter matches."""

    ids: list[uuid.UUID] = Field(default_factory=list, max_length=scope_gate.MAX_BULK)
    filter: TriageFilter | None = None


@router.post("/add-to-inventory")
async def add_ctem_signals_to_inventory(
    body: SignalInventoryAdd,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Declare the subjects of the selected unmatched signals in the organization profile, then decide them again.

    An administrator only: it writes one profile version (a host becomes an
    asset, a software a software product, an identity its email domain as an
    owned domain). Only unmatched (``to_validate``) signals count; the others
    are left as they are. A signal the gate confirms opens its case at the
    next sweep, never one case per signal here. 422 when the profile would
    not validate.
    """
    _require_xtm_one()
    if bool(body.ids) == (body.filter is not None):
        raise HTTPException(status_code=422, detail="Give either ids or a filter")
    organization_id = await _organization_id(db)
    rows = await signals.select_signals(
        db,
        organization_id=organization_id,
        recorded_by=None,
        ids=body.ids or None,
        state=body.filter.state if body.filter else None,
        trigger_path=body.filter.trigger_path if body.filter else None,
        limit=scope_gate.MAX_BULK,
    )
    actor = (getattr(admin, "name", None) or getattr(admin, "email", None) or str(admin.id))[:200]
    try:
        result = await scope_gate.add_to_inventory(
            db, rows, organization_id=organization_id, admin_id=admin.id, actor=actor
        )
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await db.commit()
    return {"matched": len(rows), **result}


@router.get("/{signal_id}/primary-assets/{primary_asset}/supporting-assets")
async def list_ctem_signal_supporting_assets(
    signal_id: uuid.UUID,
    primary_asset: str,
    q: str = Query(default="", max_length=200),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=scope_gate.SUPPORTING_PAGE_MAX),
    sort: Literal["asset", "through"] = Query(default="asset"),
    direction: Literal["asc", "desc"] = Query(default="asc"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The inventory assets through which one signal reaches one primary asset, paged (#1979).

    The loop trace's primary asset card lists them with their real total, where
    the decision record keeps only the first chains. Same read rule as the
    signal itself: 404 for a signal the caller cannot read. *primary_asset* is
    its name or key; *q* filters by asset or group name; *sort* and *direction*
    order the whole list before the page is cut (UX r1 B3 on #1995).
    """
    _require_xtm_one()
    row = await signals.get_signal(
        db, signal_id, organization_id=await _organization_id(db), recorded_by=await _reader(db, user)
    )
    if row is None:
        raise HTTPException(status_code=404, detail="No such signal")
    return await scope_gate.supporting_assets(
        db, row, primary_asset, query=q, offset=offset, limit=limit, sort=sort, direction=direction
    )


@router.get("/{signal_id}")
async def get_ctem_signal(
    signal_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One signal the caller may see; 404 otherwise.

    An unmatched (``to_validate``) signal also carries ``unmatched_retention_days``
    (#2726), the window after which an unseen one is deleted, for its next step.
    """
    _require_xtm_one()
    row = await signals.get_signal(
        db, signal_id, organization_id=await _organization_id(db), recorded_by=await _reader(db, user)
    )
    if row is None:
        raise HTTPException(status_code=404, detail="No such signal")
    shape = signals.to_dict(row)
    # #4277: the trace drawer's chip reads "Case closed" for a signal of a closed case, as its list row does.
    shape["case_state"] = await signals.signal_case_state(db, row)
    # #4447: the loop trace places the stages after "Case opened" from the case's status and history.
    shape["case_progress"] = await signals.signal_case_progress(db, row, admin=bool(getattr(user, "is_admin", False)))
    if row.state == "to_validate":
        # #4282: a parked signal is never deleted, so its window is 0 whatever the setting says
        # (the loop trace then reads its inventory sentence, never "Deleted if not seen").
        shape["unmatched_retention_days"] = 0
    return shape
