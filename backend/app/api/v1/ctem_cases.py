# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases API (#11545): list, read and change the organization's shared cases.

Cases are shared; their content is not (#11613). Every route renders a case
for the caller through ``services/ctem/reporting/cases_view.py`` from the caller's own
source read: a case with no issue the caller sees is absent from the list and
the counts and a 404 on read or change; an issue the caller cannot see is a
"Restricted" row; priority, scores and counts cover what the caller sees.

XTM One mode only. A case groups the open exposures one remediation closes;
the rules are ``services/ctem/cases/cases.py``, the writes ``services/ctem/cases/cases_store.py``,
the design ``dev-docs/ctem-cases.md``. No model call: the routes stay open
with AI off, like the posture they come from.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import inspect
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin, require_agentic_ai
from app.core.config import settings
from app.core.database import async_session, get_db, release_db_connection_before_loop
from app.core.redis import redis_client
from app.models.ctem_case import CASE_STATES, OPEN_STATES
from app.models.ctem_signal import TRIGGER_PATHS
from app.models.user import User
from app.services.ctem.assets import case_assets, case_versions, version_match, version_missing
from app.services.ctem.assets import case_version_history as version_history
from app.services.ctem.cases import (
    case_locks,
    case_merge,
    case_names,
    case_publish,
    case_routing,
    case_stall,
    manual_opening,
    person_fix,
    recompute_answer,
    remediation_preconditions,
    validation_record,
)
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import kept_devices as kept_devices_store
from app.services.ctem.core import access as ctem_access
from app.services.ctem.core.shared_reads import SharedReads
from app.services.ctem.core.verticals import normalize_vertical
from app.services.ctem.decisions import case_gate_records_view as case_gates_view
from app.services.ctem.reporting import case_audit_view, case_waits, validation_steps
from app.services.ctem.reporting import cases_list_query as list_query_of
from app.services.ctem.reporting import cases_overview as overview
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.reporting import loop_measures as measures
from app.services.ctem.reporting.case_chat import CaseChatTarget
from app.services.ctem.risks import accepted_risks
from app.services.ctem.scoping import named_updates, pending_events, person_choice
from app.services.ctem.signals import signals as signal_store
from app.services.ctem.ticketing import ticketing
from app.services.organizations import get_primary
from app.services.workspaces import viewer_scope

logger = logging.getLogger(__name__)

router = APIRouter()

CaseState = Literal[
    "new",
    "analyzing",
    "waiting_decision",
    "remediating",
    "validating",
    "mitigated_watching",
    "resolved",
    "accepted_risk",
]


class CaseValidation(BaseModel):
    """A validation reference (#857): an OpenAEV run or re-test, a provider re-scan, a directory check.

    ``passed`` or ``not_exposed`` resolves the case (``mitigation_only``: to
    mitigated, watching, the re-test stays on); ``failed`` reopens a resolved or
    watched case; ``pending`` only records it.
    """

    provider: str = Field(min_length=1, max_length=40)
    kind: str = Field(default="validation", min_length=1, max_length=40)
    ref: str = Field(min_length=1, max_length=300)
    result: Literal["passed", "not_exposed", "failed", "pending"]
    mitigation_only: bool = False
    note: str | None = Field(default=None, max_length=validation_record.VALIDATION_NOTE_MAX)
    #: The target asset groups in the order they were tested.
    run_order: list[str] | None = Field(default=None, max_length=20)
    #: #1500: remediation (a version inventory) or validation (a test); a patch or upgrade case resolves
    #: only on remediation evidence. #2118: exposure, a passive read confirming the case affected (failed only).
    evidence_type: Literal["remediation", "validation", "exposure"] | None = None
    #: #4303: how the evidence was read (an active scan or a passive third-party lookup) and when the
    #: source itself observed it; a stale or undated passive exposure read is stored not conclusive.
    source_mode: Literal["active", "passive"] | None = None
    observed_at: datetime | None = None


class CaseChange(BaseModel):
    """A change of one or several cases; a state change carries its reason or evidence.

    A field it does not know is refused with its name (#7345), never dropped behind a 200.
    """

    model_config = ConfigDict(extra="forbid")

    state: CaseState | None = None
    owner_user_id: uuid.UUID | None = None
    #: A platform group owning the case as a team (#5246), alone: no person owner is kept (#5271);
    #: exclusive with ``owner_user_id`` and ``clear_owner``.
    owner_group_id: uuid.UUID | None = None
    clear_owner: bool = False
    due_at: datetime | None = None
    reason: str | None = Field(default=None, max_length=1000)
    evidence: str | None = Field(default=None, max_length=1000)
    accepted_until: datetime | None = None
    #: The person says the accepted risk has no end date (#6744).
    no_end_date: bool = False
    note: str | None = Field(default=None, max_length=2000)
    #: How a move to resolved closes the case (#4200): checked by the state rules per case, so an
    #: unknown kind fails that case alone in bulk; none keeps the kind a resolve derives (#2675).
    resolution_kind: str | None = Field(default=None, max_length=40)

    @model_validator(mode="after")
    def _one_owner(self) -> CaseChange:
        if self.owner_group_id is not None and (self.owner_user_id is not None or self.clear_owner):
            raise ValueError("give the owner as a person (owner_user_id) or a team (owner_group_id), not both")
        return self


class CaseUpdate(CaseChange):
    """A change of one case."""

    #: The fixed version a person read somewhere no connected source did (#7345), with where, and of which product
    #: (the case's own when absent).
    fixed_version: str | None = Field(default=None, min_length=1, max_length=100)
    fixed_version_source: str | None = Field(default=None, max_length=500)
    fixed_version_product: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def _whole_fix(self) -> CaseUpdate:
        if self.fixed_version is None and (self.fixed_version_source or self.fixed_version_product):
            raise ValueError("fixed_version_source and fixed_version_product go with fixed_version")
        return self


class CaseSplit(BaseModel):
    """Split open issues (``source:external_id``) out of their cases into a new manual case."""

    title: str = Field(min_length=1, max_length=300)
    issue_ids: list[str] = Field(min_length=1, max_length=500)
    reason: str | None = Field(default=None, max_length=1000)
    #: Copy the loop context the source cases agree on to the new case (#3111).
    inherit: bool = True


class CaseOpenFromSignals(BaseModel):
    """The signals a person opens cases from (#7337), one case per fix."""

    signal_ids: list[uuid.UUID] = Field(min_length=1, max_length=manual_opening.MAX_SIGNALS)


class CaseOpen(BaseModel):
    """Open cases by hand (#7337): from signals, or from what no source reported (a title, a severity, its assets).

    From signals, each case takes its title, severity and owner from them, as any other case.
    """

    reason: str = Field(min_length=1, max_length=1000)
    signal_ids: list[uuid.UUID] = Field(default_factory=list, max_length=manual_opening.MAX_SIGNALS)
    title: str | None = Field(default=None, max_length=300)
    severity: Literal["P1", "P2", "P3"] | None = None
    asset_ids: list[uuid.UUID] = Field(default_factory=list, max_length=manual_opening.MAX_ASSETS)
    owner_user_id: uuid.UUID | None = None
    #: A team (a platform group) owns the case instead of a person.
    owner_group_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_way(self) -> CaseOpen:
        self.reason = self.reason.strip()
        self.title = " ".join((self.title or "").split()) or None
        if not self.reason:
            raise ValueError("a case opened by hand needs a reason")
        own = self.title or self.severity or self.asset_ids or self.owner_user_id or self.owner_group_id
        if self.signal_ids and own:
            raise ValueError("give signal_ids, or a title with its severity, assets and owner, not both")
        if not self.signal_ids and not self.title:
            raise ValueError("give signal_ids, or a title")
        if self.owner_user_id is not None and self.owner_group_id is not None:
            raise ValueError("give the owner as a person (owner_user_id) or a team (owner_group_id), not both")
        return self


class CaseMerge(BaseModel):
    """Merge cases into one surviving case, which keeps its state, owner and history."""

    target_id: uuid.UUID
    case_ids: list[uuid.UUID] = Field(min_length=1, max_length=50)
    reason: str | None = Field(default=None, max_length=1000)


class CaseTicketRelink(BaseModel):
    """Replace a case's ticket that no longer exists (#3174): link *key*, or open a new ticket without one."""

    key: str | None = Field(default=None, max_length=120)


class CaseTicketDetach(BaseModel):
    """Detach a case's managed ticket (#4935): out of the sync, kept in history, no new ticket."""

    reason: str | None = Field(default=None, max_length=500)


class CaseBulkUpdate(CaseChange):
    """One change applied to several cases; each case is checked and changed on its own."""

    case_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)


def _require_xtm_one() -> None:
    if settings.is_copilot_like:
        raise HTTPException(status_code=404, detail="CTEM cases are only available in XTM One mode")


async def _require_ctem_right(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    """Every route of the case API: 403 for a person with no CTEM right (#2441), in XTM One mode."""
    if settings.is_copilot_like:
        return  # each route answers its own 404 there
    reason = await ctem_access.refusal(db, user, write=False)
    if reason is not None:
        raise HTTPException(status_code=403, detail=reason)


router.dependencies.append(Depends(_require_ctem_right))


async def _organization_id(db: AsyncSession) -> uuid.UUID:
    primary = await get_primary(db)
    if primary is None:
        raise HTTPException(status_code=404, detail="No organization set up yet")
    return primary.id


def _with_history(running: dict[str, Any] | None, events: list[Any]) -> dict[str, Any] | None:
    """*running* with ``history``: the per-device changes the recomputes recorded, newest first (#1694)."""
    if running is None:
        return None
    return {**running, "history": version_history.history_of(events)}


def demo_hidden_from(case: Any, user: Any) -> bool:
    """True when *case* is a demo copy (#3475) and *user* is not an administrator: answered as not found."""
    return bool(getattr(case, "demo", False)) and not bool(getattr(user, "is_admin", False))


async def _busy(db: AsyncSession, exc: DBAPIError, case_id: object) -> HTTPException:
    """The 409 of a write whose case row another transaction held past the lock timeout (#2517): retryable.

    Any other database error is raised again as it is.
    """
    if not case_locks.is_lock_wait(exc):
        raise exc
    await db.rollback()
    return HTTPException(status_code=409, detail=await recompute_answer.busy_answer_now(case_id))


async def visible_case(
    db: AsyncSession,
    case_id: uuid.UUID,
    user_id: str,
    vertical: str,
    *,
    read_only: bool = False,
    for_update: bool = False,
) -> tuple[Any, dict[str, Any]] | None:
    """The stored case and its rendering for *user_id*, ``None`` when they see none of its issues.

    *read_only* (the case page's read, #1986) lets a view retired by a generation bump
    answer for this case's members while the new one builds; a change always reads the
    view of the current generation. *for_update* (#2373): a change locks the case row
    until its commit, so concurrent writes of one case are serialized.
    """
    organization_id = await _organization_id(db)
    try:
        found = await store.get_case(db, case_id, organization_id=organization_id, for_update=for_update)
    except DBAPIError as exc:
        raise await _busy(db, exc, case_id) from exc
    if found is None:
        return None
    case, rows, events = found
    members = [f"{r.source}:{r.external_id}" for r in rows] if read_only else None
    view = await view_of.viewer_view(db, user_id, vertical, members=members)
    view = await validation_steps.readable_sources(db, user_id, case, view)
    rendered = view_of.hydrate(case, rows, events, view)
    if rendered is None:
        return None
    await validation_steps.with_links(db, user_id, case, rendered, view)
    # The list's asset-count rule on the single read (#1704): list and case read agree.
    version_history.with_asset_count(rendered, events)
    # Jira ticket links stored on the API gateway are served on the Jira site (#3924).
    await ticketing.person_ticket_links(db, [rendered])
    if not read_only and not for_update:
        # #6705: what a change answers says the same as the case page, which reconciles its own body.
        await version_match.reconcile_rows_unverified(db, [rendered])
    return found, rendered


async def list_view(db: AsyncSession, user_id: str, vertical: str) -> view_of.ViewerView:
    """The caller's view for a list read (#2092): an older view while the new one builds, else 503.

    A list never builds the whole view on the request (400 s on ctem.one after a
    case-opening drain): with no view to answer from after a short wait, the
    caller gets a 503 with ``Retry-After`` and retries.
    """
    try:
        return await view_of.viewer_view(db, user_id, vertical, stale_ok=True)
    except view_of.ViewRebuildingError as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": str(exc.retry_after)}) from exc


async def require_acts_on(db: AsyncSession, user: User, rows: list[Any], vertical: str) -> None:
    """403 unless *user* holds a CTEM decide right or is an administrator (#1748, #2441)."""
    if not await view_of.acts_on_case(db, user, rows, vertical):
        reason = await ctem_access.refusal(db, user, write=True)
        raise HTTPException(status_code=403, detail=reason or ctem_access.VIEW_ONLY_MESSAGE)


#: The refusal of an owner who sees none of the case's issues.
OWNER_BLIND_MESSAGE = "the owner must be able to see this case's issues in the source products"
#: The refusal of a team none of whose active managers or members sees the case's issues (#5271).
TEAM_BLIND_MESSAGE = "no active member of this team can see this case's issues in the source products"


async def check_owner_sees(db: AsyncSession, rows: list[Any], owner_user_id: uuid.UUID | None, vertical: str) -> None:
    """Refuse an owner who sees none of the case's issues in the source products (their own read)."""
    if owner_user_id is None:
        return
    if not view_of.owner_sees(rows, await view_of.viewer_view(db, str(owner_user_id), vertical)):
        raise rules.CaseRuleError(OWNER_BLIND_MESSAGE)


async def check_team_sees(db: AsyncSession, rows: list[Any], group_id: uuid.UUID, vertical: str) -> None:
    """Refuse a team owner none of whose active managers or members sees the case's issues (#5271)."""
    from app.services.ctem.risks import team_members

    for person in await team_members.team_member_ids(db, group_id):
        if view_of.owner_sees(rows, await view_of.viewer_view(db, str(person), vertical)):
            return
    raise rules.CaseRuleError(TEAM_BLIND_MESSAGE)


@router.get("")
async def list_ctem_cases(
    vertical: str | None = Query(default=None),
    state: CaseState | None = Query(default=None),
    priority: Literal["critical", "high", "medium", "low"] | None = Query(default=None),
    owner_user_id: uuid.UUID | None = Query(default=None),
    owner_group_id: uuid.UUID | None = Query(default=None),
    asset: str | None = Query(default=None, max_length=300),
    primary_asset: str | None = Query(default=None, max_length=200),
    signal_type: list[str] | None = Query(default=None, max_length=len(TRIGGER_PATHS) + 1),
    limit: int = Query(default=50, ge=1, le=store.MAX_PAGE),
    offset: int = Query(default=0, ge=0),
    include_demo: bool = Query(default=False),
    asset_group: uuid.UUID | None = Query(default=None),
    asset_id: uuid.UUID | None = Query(default=None),
    open_only: bool = Query(default=False),
    sort: Literal["title", "state", "priority", "due"] | None = Query(default=None),
    order: Literal["asc", "desc"] = Query(default="asc"),
    q: str = Query(default="", max_length=100),
    scope: str | None = Query(default=None, max_length=40),
    quick: str = Query(default="", max_length=200),
    f: list[str] | None = Query(default=None, max_length=80),
    list_sort: str | None = Query(default=None, max_length=40),
    list_order: Literal["asc", "desc"] = Query(default="desc"),
    group: str | None = Query(default=None, max_length=40),
    columns: str | None = Query(default=None, max_length=40),
    *,
    response: Response,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """One page of the cases the caller sees and their counts by state (the board and the list).

    ``owner_user_id`` keeps the cases that person owns or a team they belong to owns (#2577);
    ``owner_group_id`` keeps the cases that team owns (#5271).
    ``asset`` keeps the cases one of whose issues the caller sees names that asset: every device of that name.
    ``asset_id`` keeps the cases on that one inventory asset, the asset page's cases (#6688).
    Both, and ``asset_group``, also keep a case the caller sees one of whose checks names the asset (#7472): its row
    carries ``listed_by_check`` (why, asset, result, at), and its device counts stay as they are.
    ``primary_asset`` keeps the cases one of whose issues reaches that primary asset (#1980 S2).
    ``signal_type`` (repeatable) keeps the cases one of whose signals the caller sees has one of
    those trigger paths; ``none`` keeps the cases with no such signal (split, legacy; #2556).
    ``include_demo`` adds the demo copies (#3475), hidden from the list, the board and the counts
    otherwise; administrators only, ignored for anyone else. The ``Server-Timing`` header names
    the time of each phase (#1986).

    #5204: ``asset_group`` keeps the cases on any asset of that inventory group, each case once (the
    asset group page); ``open_only`` keeps every case not resolved; ``sort`` (``title``, ``state``,
    ``priority``, ``due``) and ``order`` order the whole filtered set before the page; ``q`` keeps the
    cases whose title holds it; ``total`` answers the rows of that set, so a table pages on the server.

    #6141: ``scope`` puts the read in the Cases list's server mode: the list sends its scope (``open``,
    ``waiting_decision``, ``closed``, ``all``, ``in_work`` or one status), its toggles (``quick``, comma
    separated), its filters (``f=key:value``, repeatable), its search (``q`` over fix, product and
    version), its sort (``list_sort``, ``list_order``) and its grouping (``group``), and gets one page of
    the matching rows with ``total``, ``chip_counts``, ``facet_counts`` and ``group_counts`` over the whole
    read. ``columns`` (``state`` or ``phase``): the Kanban's ``column_counts``, every match per column, the
    order of the rows kept (the board holds one page, its headers count every match). The history phases
    run for the page alone (and for the scoped rows a history filter, sort, group or columns read), never
    for every case the viewer sees.
    """
    _require_xtm_one()
    list_query: list_query_of.ListQuery | None = None
    if scope is not None:
        list_query = _list_query(scope, quick, f, q, list_sort, list_order, group, columns)
    include_demo = include_demo and bool(getattr(user, "is_admin", False))
    signal_types = _signal_type_filter(signal_type)
    phases = view_of.start_timing()
    vertical = normalize_vertical(vertical or getattr(user, "ctem_vertical", None))
    primary = await get_primary(db)
    if primary is None:
        # A deployment with no organization context yet holds no case: an empty
        # list, never a 404 the stage pages would show as a failed read.
        return {
            "vertical": vertical,
            "counts": {s: 0 for s in CASE_STATES},
            "cases": [],
            "details_unavailable": [],
            "details_unavailable_reasons": {},
            "ticketing": {"connected": False, "reason": ticketing.NOT_CONNECTED, "settings": ticketing.SETTINGS_PATH},
            "total": 0,
        }
    assets: tuple[tuple[str, str], ...] | None = None
    if asset_id is not None or asset_group is not None:
        assets = await _inventory_assets(db, primary.id, asset_id=asset_id, group_id=asset_group)
    # Cases stay current with no button (s.4.3): a viewer whose last recompute is
    # older than the interval gets one in the background; the list re-reads on its frame.
    from app.services.ctem.cases import cases_refresh as refresh

    # Off the read (#3164): the check never changes this answer, the list re-reads on the frame.
    refresh.start_refresh_on_open(primary.id, str(user.id), vertical)
    # #7315: no pooled connection is held while the read waits for its slot; the next statement takes one again.
    await release_db_connection_before_loop(db)
    read = await _shared_list_read(
        _ListFilters(
            organization_id=primary.id,
            user_id=str(user.id),
            vertical=vertical,
            include_demo=include_demo,
            state=state,
            owner_user_id=str(owner_user_id) if owner_user_id else None,
            owner_group_id=str(owner_group_id) if owner_group_id else None,
            priority=priority,
            asset=asset,
            primary_asset=primary_asset,
            signal_types=tuple(signal_types),
            assets=assets,
            open_only=open_only,
        ),
        continuation=offset > 0,
    )
    view, counts = read.view, read.counts
    list_extra: dict[str, Any] = {}
    if list_query is not None:
        list_query = list_query_of.replace_viewer(list_query, str(user.id), await _my_teams(db, user.id))
        async with view_of.timed("list-query"):
            matched, list_extra = await _list_mode(db, read, list_query, primary.id)
        ordered = matched
    else:
        matched = search_rows(read.rows, q)
        ordered = sort_rows(matched, sort, order) if sort else matched
    # Each page owns its rows: the phases below write on them, the shared read stays as built.
    rows = copy.deepcopy(ordered[max(0, offset) : max(0, offset) + max(1, limit)])
    # The CTEM phase of each case on the page and what it waits on (#1503): the list groups by
    # phase, the Kanban lays its columns out by it, a case waiting for decision says on whom.
    from app.services.ctem.cases import case_delete

    case_ids = [uuid.UUID(row["id"]) for row in rows]
    async with view_of.timed("history"):
        # The columns a position and an origin are read from, never whole event rows (#4152): the
        # notes' bodies, the evidences and every device snapshot of a page's cases were loaded here.
        history = await store.position_events_of(db, case_ids)
        # The newest running-versions record, for the rows the inventory counts only.
        versions = await store.latest_versions_of(
            db, [case_id for case_id, row in zip(case_ids, rows, strict=True) if version_history.reads_inventory(row)]
        )
    with view_of.timed_sync("position"):
        for case_id, row in zip(case_ids, rows, strict=True):
            events = history.get(case_id, [])
            row.update(view_of.case_position(events, view, row.get("owner_user_id"), state=row.get("state")))
            # How the case came to be (#1723): the list's "Opened by" filter, the same reading as bulk-delete.
            row["opened_by"] = case_delete.origin(events)
            # Issues that name no asset: the inventory count, else "unknown" with its reason (#1694).
            version_history.with_asset_count(row, versions.get(case_id, []))
            # #6247: the inventory's primary asset links could not be read for this view: the row's
            # primary assets are unknown, never "none".
            row["primary_assets_unread"] = bool(view.primary_assets_unread)
    # #6705: the machines the open evidence requests ask the version of, from the same history.
    version_missing.with_requests(rows, history)
    # #5903: the inventory's running versions clear "no running version reported", as the case read does.
    # #6247: shared per case version across requests, off this session, within a budget; a row not read says so.
    async with view_of.timed("versions"):
        versions_unread = await version_match.reconcile_rows_unverified(db, rows)
    # A New case's place in the catch-up backlog, or its spent asks (#2811): the Waits on column.
    async with view_of.timed("catch-up"):
        await case_routing.with_catch_up(db, rows)
    # When the loop looks again at a deferred case, and for what (#4309): its armed loop reminder.
    async with view_of.timed("next-check"):
        await case_stall.with_next_check(db, rows)
    # What each open case waits on, one reading for the list, the Kanban, the filter and the case page (#7226);
    # a row the list's own history read already answered keeps its answer.
    async with view_of.timed("waits-on"):
        await case_waits.with_waits(db, rows, primary.id, catch_up_read=True)
    visibility = read.visibility
    async with view_of.timed("extras"):
        target = await ticketing.ticketing_target(db)
        fresh = await refresh.freshness(vertical)
        # Jira ticket links stored on the API gateway are served on the Jira site (#3924).
        await ticketing.person_ticket_links(db, rows)
    body = {
        "vertical": vertical,
        "counts": {s: counts.get(s, 0) for s in CASE_STATES},
        "cases": rows,
        # The open cases the caller is refused (hidden_cases) or the view could not judge now
        # (unjudged_cases, #2113), by state, with the view's condition: the list is never the org total.
        **visibility,
        "details_unavailable": view.missing,
        # Why each of those products did not answer this viewer's read (#1852): rejected, too_large,
        # timeout, not_connected or unavailable, so the empty state says what failed.
        "details_unavailable_reasons": {p: view.reasons.get(p, "unavailable") for p in view.missing},
        # #6247: why the primary asset index could not be read for this view (None: read).
        "primary_assets_unread": view.primary_assets_unread,
        # Whether a ticketing target is declared (CTEM-19-UI, #1032): the case
        # screens say "No ticketing connected" with the settings link.
        "ticketing": target,
        # When the cases were last recomputed, and a product that did not answer since (s.4.3).
        "freshness": fresh,
        # The label of each trigger path a row's signal_types names (#2556): the Signal type filter.
        "signal_types": SIGNAL_TYPE_LABELS,
        # #5204: the rows of the whole filtered read, so a table pages on the server.
        "total": len(matched),
        # #5271: the teams the caller manages or belongs to: their cases are the caller's too ("Mine").
        "my_team_ids": await _my_teams(db, user.id),
        # #6141: the chip, facet and group counts of the list's server mode.
        **list_extra,
        # #6247: the rows whose inventory versions were not read (failed, or still reading): each row says
        # why in ``version_inventory_unread``; the next read answers them.
        "versions_unread": versions_unread,
    }
    response.headers["Server-Timing"] = view_of.server_timing(phases)
    # The same phases in the logs (#4152): the list p90 is read from them, never from a browser.
    logger.info("CTEM cases: list page of %s: %s", user.id, view_of.server_timing(phases))
    return body


#: #6141: past this many scoped rows, the history facets (phase, opened by, waits on) are counted only
#: when one of them filters, sorts or groups the list: their read is one query per batch of cases.
HISTORY_FACET_CAP = 500


def _list_query(
    scope: str,
    quick: str,
    raw_filters: list[str] | None,
    q: str,
    list_sort: str | None,
    list_order: str,
    group: str | None,
    columns: str | None = None,
) -> list_query_of.ListQuery:
    """The Cases list state of a server-mode read (#6141); 422 on a value the list does not know."""
    if not list_query_of.is_scope(scope):
        raise HTTPException(status_code=422, detail=f"Unknown scope {scope}")
    toggles = tuple(t for t in list_query_of.TOGGLES if t in {s.strip() for s in quick.split(",")})
    try:
        filters = list_query_of.parse_filters(raw_filters)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    sort_key = list_sort or "last_change"
    if sort_key not in list_query_of.SORTS:
        raise HTTPException(status_code=422, detail=f"Unknown list_sort {sort_key}")
    if group and group not in list_query_of.GROUPS:
        raise HTTPException(status_code=422, detail=f"Unknown group {group}")
    if columns and columns not in list_query_of.KANBAN_COLUMNS:
        raise HTTPException(status_code=422, detail=f"Unknown columns {columns}")
    return list_query_of.ListQuery(
        scope=scope,
        toggles=toggles,
        filters=filters,
        q=q,
        sort=sort_key,
        order=list_order,
        group=group or None,
        columns=columns or None,
    )


async def _my_teams(db: AsyncSession, user_id: uuid.UUID) -> list[str]:
    from app.services.ctem.cases import case_owner as owner_of

    return await owner_of.teams_of_person(db, user_id)


async def _owner_names(db: AsyncSession, rows: list[dict[str, Any]]) -> dict[str, str]:
    """Owner id -> name (a team's name, else a person's), for the CTEM owner sort (#6141)."""
    from sqlalchemy import select

    from app.models.group import Group

    team_ids = {str(r["owner_group_id"]) for r in rows if r.get("owner_group_id")}
    user_ids = {str(r["owner_user_id"]) for r in rows if r.get("owner_user_id")}
    names: dict[str, str] = {}
    if team_ids:
        result = await db.execute(select(Group.id, Group.name).where(Group.id.in_([uuid.UUID(t) for t in team_ids])))
        names.update({str(i): str(n or "") for i, n in result.all()})
    if user_ids:
        result = await db.execute(select(User.id, User.full_name).where(User.id.in_([uuid.UUID(u) for u in user_ids])))
        names.update({str(i): str(n or "") for i, n in result.all()})
    return names


async def _with_list_history(
    db: AsyncSession, rows: list[dict[str, Any]], view: Any, organization_id: uuid.UUID
) -> None:
    """Add the history fields the list filters, sorts and groups on (phase, opened by, waits on), in place."""
    from app.services.ctem.cases import case_delete

    history = await store.position_events_of(db, [uuid.UUID(r["id"]) for r in rows])
    for row in rows:
        events = history.get(uuid.UUID(row["id"]), [])
        row.update(view_of.case_position(events, view, row.get("owner_user_id"), state=row.get("state")))
        row["opened_by"] = case_delete.origin(events)
    await case_stall.with_next_check(db, rows)
    await case_waits.with_waits(db, rows, organization_id)


async def _list_mode(
    db: AsyncSession, read: _ListRead, query: list_query_of.ListQuery, organization_id: uuid.UUID
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The ordered matches of the Cases list's state and its counts (#6141).

    The rows the scope and toggles keep are the only ones the history fields are read for, and only
    when a history filter, sort or grouping needs them or they are few enough to count the history
    facets: the Open scope of a deployment with 1,300 cases reads the history of its 39 open cases.
    """
    now = datetime.now(UTC)
    scoped = [
        r for r in list_query_of.quick_filtered(read.rows, query, now) if list_query_of.matches_search(r, query.q)
    ]
    history_read = query.needs_history() or len(scoped) <= HISTORY_FACET_CAP
    if history_read:
        # Copies: the shared read stays as built for the other pages (#4166).
        scoped = copy.deepcopy(scoped)
        await _with_list_history(db, scoped, read.view, organization_id)
    names = await _owner_names(db, scoped) if query.sort == "owner" else {}
    found = list_query_of.answer(scoped, query, now, names, history_read=history_read, chips_from=read.rows)
    extra: dict[str, Any] = {"chip_counts": found.chip_counts, "facet_counts": found.facet_counts}
    if found.group_counts is not None:
        extra["group_counts"] = found.group_counts
    if found.column_counts is not None:
        extra["column_counts"] = found.column_counts
    return found.rows, extra


@dataclass(frozen=True)
class _ListFilters:
    """What one list read depends on, its page aside (#4166): equal filters, equal answer."""

    organization_id: uuid.UUID
    user_id: str
    vertical: str
    include_demo: bool
    state: str | None
    owner_user_id: str | None
    priority: str | None
    asset: str | None
    primary_asset: str | None
    signal_types: tuple[str, ...]
    #: The ``(id, name)`` of the inventory assets of the read: one asset (#6688) or an asset group's (#5204).
    assets: tuple[tuple[str, str], ...] | None = None
    open_only: bool = False
    #: #5271: the team whose cases the read keeps (``None``: no team filter).
    owner_group_id: str | None = None


#: #5204: the priority rank the ``priority`` sort reads, most urgent first.
_PRIORITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def search_rows(rows: list[dict[str, Any]], q: str) -> list[dict[str, Any]]:
    """The rows whose title holds *q*, case and spaces folded (#5204); an empty *q* keeps every row."""
    wanted = " ".join(q.split()).casefold()
    if not wanted:
        return rows
    return [r for r in rows if wanted in " ".join(str(r.get("title") or "").split()).casefold()]


def sort_rows(rows: list[dict[str, Any]], sort: str, order: str) -> list[dict[str, Any]]:
    """*rows* ordered by one list column (#5204), the list order kept as the tie-break; a missing due date last."""
    reverse = order == "desc"
    if sort == "due":
        dated = [r for r in rows if r.get("due_at")]
        undated = [r for r in rows if not r.get("due_at")]
        return sorted(dated, key=lambda r: str(r["due_at"]), reverse=reverse) + undated
    if sort == "priority":
        return sorted(rows, key=lambda r: _PRIORITY_ORDER.get(str(r.get("priority")), 9), reverse=reverse)
    if sort == "state":
        rank = {s: i for i, s in enumerate(CASE_STATES)}
        return sorted(rows, key=lambda r: rank.get(str(r.get("state")), len(rank)), reverse=reverse)
    return sorted(rows, key=lambda r: str(r.get("title") or "").casefold(), reverse=reverse)


async def _inventory_assets(
    db: AsyncSession, organization_id: uuid.UUID, *, asset_id: uuid.UUID | None, group_id: uuid.UUID | None
) -> tuple[tuple[str, str], ...]:
    """The ``(id, name)`` of one inventory asset (#6688), or of each of an asset group (#5204); 404 when unknown."""
    from app.services.inventory import asset_store

    try:
        return await asset_store.assets_by_id(db, organization_id, asset_id=asset_id, group_id=group_id)
    except asset_store.UnknownInventoryIdError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


#: #7315: the reads of every case of the organization (the list, the overview, the measures) running at once on this
#: worker, across every viewer: each holds all the cases, their members and their history in memory.
WHOLE_READS_AT_ONCE = 4
_whole_read_slots = asyncio.Semaphore(WHOLE_READS_AT_ONCE)


@dataclass(frozen=True)
class _ListRead:
    """Every row of one list read, sorted, with its counts, its view and its visibility (#4166)."""

    view: view_of.ViewerView
    rows: list[dict[str, Any]]
    counts: dict[str, int]
    visibility: dict[str, Any]


#: The list reads in flight on this worker, by filters (#4166). The Cases list reads every page of a
#: read at once (``readAllCtemCases``: pages 2..N in parallel); each page re-read every case, the
#: viewer's view and every summary before keeping its 200 rows (ctem.one: 3 to 5 reads of 0.9 to
#: 2.7 s at the same second per page load). Pages started while one read runs now share it; a read
#: started after it ended reads again, so a change committed before a read is never missed.
_list_reads: dict[_ListFilters, asyncio.Task[_ListRead]] = {}

#: Seconds a list read that ended still answers the next pages of the same read (#4671). The pages
#: 2..N of one load arrive once page 1 ended (ctem.one: "list-shared" seen once in 19 page lines),
#: so each re-read every case, the view and every row (0.4 to 0.65 s a page). A first page always
#: reads: a change committed before a load is never answered from an earlier one.
CONTINUATION_SECONDS = 5.0

#: The list reads that ended on this worker, by filters: when they ended (monotonic) and the read.
_ended_list_reads: dict[_ListFilters, tuple[float, _ListRead]] = {}
#: The clock of the continuation window (tests swap it, never the event loop's own).
_continuation_clock = time.monotonic


def _recent_list_read(filters: _ListFilters, now: float) -> _ListRead | None:
    """The read of *filters* that ended under :data:`CONTINUATION_SECONDS` ago; older ones are dropped."""
    for key, (ended, _read) in list(_ended_list_reads.items()):
        if now - ended > CONTINUATION_SECONDS:
            _ended_list_reads.pop(key, None)
    found = _ended_list_reads.get(filters)
    return found[1] if found is not None else None


def _remember_list_read(filters: _ListFilters, done: asyncio.Task[_ListRead]) -> None:
    if _list_reads.get(filters) is done:
        _list_reads.pop(filters, None)
    now = _continuation_clock()
    # Purged on every end too: a worker keeps the reads of the last seconds only, never one per viewer.
    _recent_list_read(filters, now)
    if done.cancelled() or done.exception() is not None:
        return
    _ended_list_reads[filters] = (now, done.result())


async def _shared_list_read(filters: _ListFilters, *, continuation: bool = False) -> _ListRead:
    """The list read of *filters*, shared with the pages of the same read on this worker.

    A read in flight is shared by every page. A *continuation* page (offset past the first page)
    is also answered by the read of its load that ended under :data:`CONTINUATION_SECONDS` ago
    (#4671); a first page never is. The read holds its own session: a page whose client goes away
    closes its request's session, never the one the other pages wait on.
    """
    task = _list_reads.get(filters)
    if task is None and continuation:
        recent = _recent_list_read(filters, _continuation_clock())
        if recent is not None:
            view_of.mark("list", "reused")
            return recent
    if task is None:
        task = asyncio.create_task(_list_read_own_session(filters), name=f"ctem-cases-list:{filters.user_id}")
        _list_reads[filters] = task
        task.add_done_callback(lambda done: _remember_list_read(filters, done))
    else:
        view_of.mark("list", "shared")
    # Shielded: a page whose client went away never cancels the read the other pages wait on.
    return await asyncio.shield(task)


async def _list_read_own_session(filters: _ListFilters) -> _ListRead:
    # The session the case page's detail reads open (#1986), defined below; tests swap it.
    async with _whole_read_slots, detail_session() as db:
        return await _list_read(db, filters)


async def _list_read(db: AsyncSession, filters: _ListFilters) -> _ListRead:
    """Every case of the read the viewer sees, in list order.

    The time of each phase is logged (#4152), so a slow list read names its slow phase: the
    ``Server-Timing`` header reaches the browser only, never the logs the p90 is read from.
    """
    laps: dict[str, float] = {}
    started = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal started
        now = time.perf_counter()
        laps[name] = (now - started) * 1000
        started = now

    async with view_of.timed("cases"):
        cases = await store.list_cases(
            db, organization_id=filters.organization_id, vertical=filters.vertical, include_demo=filters.include_demo
        )
    lap("cases")
    view = await list_view(db, filters.user_id, filters.vertical)
    lap("view")
    # A case deleted between the case read and the view read is gone, never hidden (#2113).
    async with view_of.timed("gone"):
        cases = await view_of.drop_gone(db, cases, view)
    lap("gone")
    # The owner filter also keeps the cases of a team the person manages or belongs to (#2577, #5271).
    owner_groups: list[str] = []
    if filters.owner_user_id:
        from app.services.ctem.cases.case_owner import teams_of_person

        owner_groups = await teams_of_person(db, uuid.UUID(filters.owner_user_id))
    with view_of.timed_sync("rows"):
        rows, counts = view_of.list_for_viewer(
            cases,
            view,
            state=filters.state,
            owner_user_id=filters.owner_user_id,
            owner_group_id=filters.owner_group_id,
            priority=filters.priority,
            asset=filters.asset,
            primary_asset=filters.primary_asset,
            signal_type=list(filters.signal_types),
            limit=len(cases) + 1,
            offset=0,
            owner_group_ids=owner_groups,
            assets=filters.assets,
            open_only=filters.open_only,
        )
    lap("rows")
    with view_of.timed_sync("visibility"):
        visibility = view_of.list_visibility(cases, view)
    lap("visibility")
    logger.info(
        "CTEM cases: list read of %s: %s (%d cases, %d rows)",
        filters.user_id,
        ", ".join(f"{name} {ms:.0f} ms" for name, ms in laps.items()),
        len(cases),
        len(rows),
    )
    return _ListRead(view=view, rows=rows, counts=counts, visibility=visibility)


#: The label of each trigger path, in the order of the CTEM trigger model (#2556).
SIGNAL_TYPE_LABELS: dict[str, str] = {path: signal_store.PATH_CATALOG[path][0] for path in TRIGGER_PATHS}


def _signal_type_filter(values: list[str] | None) -> list[str]:
    """The ``signal_type`` values of a list read: trigger paths or ``none``; 422 on any other."""
    wanted = [v.strip() for v in values or [] if v and v.strip()]
    unknown = sorted({v for v in wanted if v not in SIGNAL_TYPE_LABELS and v != view_of.NO_SIGNAL_TYPE})
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown signal_type {', '.join(unknown)}: a trigger path ({', '.join(TRIGGER_PATHS)}) or none",
        )
    return wanted


async def _apply_update(
    db: AsyncSession,
    case: Any,
    rows: list[Any],
    body: CaseUpdate,
    user: User,
    vertical: str,
    events: pending_events.PendingEvents | None = None,
    via: str = "case",
) -> None:
    """One case change as the caller (the owner check, then the state rules); raises CaseRuleError."""
    owner, team, set_team = await _owner_choice(db, body)
    if owner and owner != case.owner_user_id:
        await check_owner_sees(db, rows, owner, vertical)
    if team is not None and team.id != case.owner_group_id:
        # A team owner is checked on its active managers and members (#5271).
        await check_team_sees(db, rows, team.id, vertical)
    await store.update_case(
        db,
        case,
        actor=str(user.id),
        actor_kind="user",
        state=body.state,
        resolution_kind=body.resolution_kind,
        owner_user_id=owner,
        clear_owner=body.clear_owner,
        team=team,
        set_team=set_team,
        due_at=body.due_at,
        reason=body.reason,
        evidence=body.evidence,
        accepted_until=body.accepted_until,
        note=body.note,
        events=events,
        accepted=accepted_risks.Acceptance(
            by=user.id,
            at=datetime.now(UTC),
            via=via,
            reason_source="person",
            no_end_date=body.no_end_date and body.accepted_until is None,
        ),
    )
    if body.fixed_version is not None:
        await person_fix.record(
            db,
            case,
            version=body.fixed_version,
            product=body.fixed_version_product,
            source=body.fixed_version_source,
            actor=str(user.id),
            now=datetime.now(UTC),
            events=events,
        )


#: The refusal of a team that cannot take a case (#5246): none of its members or managers is active.
NO_ACTIVE_MEMBER_MESSAGE = "this team has no active member to own the case"


async def _owner_choice(db: AsyncSession, body: CaseUpdate) -> tuple[uuid.UUID | None, Any, bool]:
    """The person a change gives the case to, the team it gives it to, and whether it sets a team.

    One owner (#5271): a team (``owner_group_id``) owns the case alone, no person kept; a team
    with no active manager or member is refused. A person (``owner_user_id``) owns it alone, the
    team cleared by the store. Any other change keeps the owner.
    """
    from app.services.ctem.cases import case_owner as owner_of

    if body.owner_group_id is not None:
        team = await owner_of.team_of(db, body.owner_group_id)
        if team is None:
            raise rules.CaseRuleError(NO_ACTIVE_MEMBER_MESSAGE)
        return None, team, True
    return body.owner_user_id, None, False


@router.post("/bulk")
async def bulk_update_ctem_cases(
    body: CaseBulkUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Apply one change to several cases (the list's bulk actions).

    Each case keeps the rules of a single change: a case the caller does not see
    fails as "Case not found", a refused change fails with its rule, and the
    others are written in one commit. Answers ``updated`` (ids) and ``failed``
    (``{id, reason}``).
    """
    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    change = CaseUpdate(**body.model_dump(exclude={"case_ids"}))
    updated: list[str] = []
    failed: list[dict[str, str]] = []
    # ctem_case.owner_changed of each case given an owner, raised after the one commit (#4053).
    pending = pending_events.PendingEvents()
    for case_id in dict.fromkeys(body.case_ids):
        shown = await visible_case(db, case_id, str(user.id), vertical, for_update=True)
        if shown is None or demo_hidden_from(shown[0][0], user):
            failed.append({"id": str(case_id), "reason": "Case not found"})
            continue
        (case, rows, _), _ = shown
        if not await view_of.acts_on_case(db, user, rows, vertical):
            failed.append({"id": str(case_id), "reason": ctem_access.VIEW_ONLY_MESSAGE})
            continue
        try:
            await _apply_update(db, case, rows, change, user, vertical, pending, via="bulk")
        except rules.CaseRuleError as exc:
            failed.append({"id": str(case_id), "reason": str(exc)})
            continue
        updated.append(str(case_id))
    # A refused change wrote nothing (the rules run before any write), so one
    # commit carries exactly the cases in ``updated``.
    await db.commit()
    await case_publish.publish_pending(pending)
    return {"updated": updated, "failed": failed}


def _opening_answer(cases: list[dict[str, Any]], refused: list[manual_opening.Refused]) -> dict[str, Any]:
    return {
        "cases": cases,
        "refused": [
            {
                "signal_id": str(r.signal_id),
                "label": r.label,
                "code": r.code,
                "case_id": str(r.case_id) if r.case_id else None,
            }
            for r in refused
        ],
    }


def _opening_refusal(exc: Exception) -> HTTPException:
    """The answer of an opening that wrote nothing: a pause is a conflict, an object not seen is not found."""
    if isinstance(exc, manual_opening.OpeningPausedError):
        return HTTPException(status_code=409, detail={"code": person_choice.PAUSED, "message": str(exc)})
    return HTTPException(status_code=404, detail=str(exc))


async def _open_from_signals(
    db: AsyncSession, user: User, signal_ids: list[uuid.UUID], reason: str, events: pending_events.PendingEvents
) -> manual_opening.Opening:
    """Open the cases of the signals named as the caller, who holds the decide right and sees every one of them."""
    try:
        reader = await ctem_access.signal_writer(db, user)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    try:
        return await manual_opening.open_from_signals(
            db,
            organization_id=await _organization_id(db),
            vertical=normalize_vertical(getattr(user, "ctem_vertical", None)),
            signal_ids=signal_ids,
            choice=person_choice.PersonChoice(str(user.id), user.full_name or user.email, reason),
            reader=reader,
            events=events,
        )
    except (manual_opening.OpeningPausedError, manual_opening.UnknownObjectError) as exc:
        raise _opening_refusal(exc) from exc


@router.post("/preview")
async def preview_ctem_case_opening(
    body: CaseOpenFromSignals,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """What opening cases from these signals would do (#7337), nothing written.

    The opening itself runs and is rolled back, so the answer is what ``POST /ctem-cases`` does: the cases
    it opens (``created``, no id yet) or joins, the signals each takes, and the ones refused with their ``code``.
    """
    _require_xtm_one()
    try:
        done = await _open_from_signals(db, user, body.signal_ids, "preview", pending_events.PendingEvents())
        cases = await manual_opening.cases_of(db, done)
    except DBAPIError as exc:
        raise await _busy(db, exc, store.SPLIT_SOURCE) from exc
    finally:
        await db.rollback()
    return _opening_answer([{**c, "id": None if c["created"] else c["id"]} for c in cases], done.refused)


@router.post("")
async def open_ctem_cases(
    body: CaseOpen,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Open cases by hand (#7337), with the reason on their history: from signals, or from a title.

    From signals, one case per fix; a fix an open case already covers joins it. The choice replaces the scope
    gate's outcome and no later sighting takes it back. A signal that opens none is answered in ``refused`` with
    its ``code``: ``already_in_case``, ``accepted_risk`` or ``asset_not_running_product``. From a title, what is
    reported is recorded as a manual signal and its case opened; the same title on the same assets is one case.
    Needs the CTEM decide right (403); a signal or an asset the caller cannot see is a 404; 409 while an
    administrator paused case opening.
    """
    _require_xtm_one()
    reason = await ctem_access.refusal(db, user, write=True)
    if reason is not None:
        raise HTTPException(status_code=403, detail=reason)
    pending = pending_events.PendingEvents()
    try:
        if body.title is None:
            done = await _open_from_signals(db, user, body.signal_ids, body.reason, pending)
        else:
            done = await _open_from_title(db, user, body, body.title, pending)
        cases = await manual_opening.cases_of(db, done)
        await db.commit()
    except DBAPIError as exc:
        raise await _busy(db, exc, store.SPLIT_SOURCE) from exc
    await case_publish.publish_pending(pending)
    return _opening_answer(cases, done.refused)


async def _open_from_title(
    db: AsyncSession, user: User, body: CaseOpen, title: str, events: pending_events.PendingEvents
) -> manual_opening.Opening:
    """Record what the caller reports, open its case and give it to the owner they chose."""
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    organization_id = await _organization_id(db)
    try:
        done = await manual_opening.open_from_nothing(
            db,
            organization_id=organization_id,
            vertical=vertical,
            title=title,
            severity=body.severity or person_choice.DEFAULT_SEVERITY,
            asset_ids=body.asset_ids,
            choice=person_choice.PersonChoice(str(user.id), user.full_name or user.email, body.reason),
            events=events,
        )
    except (manual_opening.OpeningPausedError, manual_opening.UnknownObjectError) as exc:
        raise _opening_refusal(exc) from exc
    except signal_store.SignalIntakePausedError as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": str(exc.retry_after)}) from exc
    except signal_store.SignalError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if done.refused:
        # The manual signal goes with the refusal: nothing is kept of a case that did not open.
        raise HTTPException(
            status_code=409, detail={"code": done.refused[0].code, "message": manual_opening.ACCEPTED_MESSAGE}
        )
    if body.owner_user_id is not None or body.owner_group_id is not None:
        change = CaseUpdate(owner_user_id=body.owner_user_id, owner_group_id=body.owner_group_id)
        for case_id in done.created:
            await db.flush()
            found = await store.get_case(db, case_id, organization_id=organization_id, for_update=True)
            if found is None:
                continue
            try:
                await _apply_update(db, found[0], found[1], change, user, vertical, events, via="open")
            except rules.CaseRuleError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
    return done


@router.post("/split")
async def split_ctem_case(
    body: CaseSplit,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Split open issues the caller sees out of their cases into a new manual case; answers it."""
    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    organization_id = await _organization_id(db)
    view = await view_of.viewer_view(db, str(user.id), vertical)
    visible = set(view.open_ids)
    reason = await ctem_access.refusal(db, user, write=True)
    if reason is not None:
        # Only a CTEM decide right (or an administrator) changes cases (#1748, #2441).
        raise HTTPException(status_code=403, detail=reason)
    pending = pending_events.PendingEvents()
    try:
        case = await store.create_manual_case(
            db,
            organization_id=organization_id,
            vertical=vertical,
            title=body.title,
            member_ids=body.issue_ids,
            visible=visible,
            actor=str(user.id),
            reason=(body.reason or "").strip() or None,
            events=pending,
            inherit=body.inherit,
            # #5690: the new case takes the priority of the issues it holds, as the caller reads them.
            issues=view.issues,
        )
    except rules.CaseRuleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise await _busy(db, exc, store.SPLIT_SOURCE) from exc
    await db.commit()
    await case_publish.publish_pending(pending)
    shown = await visible_case(db, case.id, str(user.id), vertical)
    if shown is None:
        raise HTTPException(status_code=404, detail="Case not found")
    return shown[1]


@router.post("/merge")
async def merge_ctem_cases(
    body: CaseMerge,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Merge cases the caller sees into the surviving one; answers the survivor.

    ``not_covered`` names what an accepted survivor did not take (#6726): each is decided on its own.

    Every case named must be visible to the caller (404 otherwise, as for an
    unknown one): a person cannot fold a case they see nothing of.
    """
    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    for case_id in [body.target_id, *body.case_ids]:
        found = await visible_case(db, case_id, str(user.id), vertical)
        if found is None or demo_hidden_from(found[0][0], user):
            raise HTTPException(status_code=404, detail="Case not found")
        await require_acts_on(db, user, found[0][1], vertical)
    not_covered: list[dict[str, Any]] = []
    try:
        await case_merge.merge_cases(
            db,
            organization_id=await _organization_id(db),
            vertical=vertical,
            target_id=body.target_id,
            source_ids=body.case_ids,
            actor=str(user.id),
            reason=(body.reason or "").strip() or None,
            audit_user=user,
            # #4379: a person's merge ends the merged-away case's work, held items included.
            actor_kind="user",
            not_covered=not_covered,
        )
    except rules.CaseRuleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise await _busy(db, exc, body.target_id) from exc
    await db.commit()
    shown = await visible_case(db, body.target_id, str(user.id), vertical)
    if shown is None:
        raise HTTPException(status_code=404, detail="Case not found")
    return {**shown[1], "not_covered": not_covered}


class CaseBulkDelete(BaseModel):
    """Cases to delete (#1723): named by id, selected by a filter, or both (a named case must match it)."""

    case_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    states: list[CaseState] = Field(default_factory=list)
    #: ``legacy``: built by a source read before signals; ``signal``; ``split``.
    opened_by: Literal["legacy", "signal", "split"] | None = None
    vertical: str | None = Field(default=None, max_length=40)
    reason: str | None = Field(default=None, max_length=500)
    #: ``true`` (default) answers what would be deleted and writes nothing.
    dry_run: bool = True


async def _delete(db: AsyncSession, admin: User, cases: list[Any], reason: str | None, dry_run: bool) -> dict[str, Any]:
    from sqlalchemy.exc import DBAPIError

    from app.services.ctem.cases import case_delete

    try:
        result = await case_delete.delete_cases(db, cases, actor=admin, reason=reason, dry_run=dry_run)
        # A dry run writes nothing, so the commit is a no-op there.
        await db.commit()
    except DBAPIError as exc:
        await db.rollback()
        if case_delete.is_lock_wait(exc):
            raise HTTPException(status_code=409, detail=case_delete.LOCK_BUSY_DETAIL) from exc
        raise
    # The released signals are decided again after the commit, outside this request (#1950).
    return case_delete.hand_off_released(result)


@router.post("/bulk-delete")
async def bulk_delete_ctem_cases(
    body: CaseBulkDelete,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Delete 1 to 200 cases, administrators only (#1723); ``dry_run`` (default) writes nothing.

    Each case goes with its members and history; its open work items and armed
    timers are cancelled, its signals go back to the scope gate, its fix key is
    free for a fresh case. One audit row per case. Answers ``{dry_run, count,
    cases: [summary], unknown}``.
    """
    _require_xtm_one()
    from app.services.ctem.cases import case_delete

    if not body.case_ids and not (body.states or body.opened_by or body.vertical):
        raise HTTPException(
            status_code=422, detail="Name the cases (case_ids) or a filter (states, opened_by, vertical)"
        )
    cases, unknown = await case_delete.select_cases(
        db,
        organization_id=await _organization_id(db),
        case_ids=body.case_ids,
        states=body.states,
        opened_by=body.opened_by,
        vertical=body.vertical,
    )
    result = await _delete(db, admin, cases, body.reason, body.dry_run)
    return {**result, "unknown": unknown}


class CaseRescope(BaseModel):
    """The open cases to re-scope (#4181): a filter, named ids, or both."""

    trigger_path: list[str] = Field(default_factory=list, max_length=10)
    states: list[CaseState] = Field(default_factory=list)
    case_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    reason: str | None = Field(default=None, max_length=500)
    cursor: str | None = Field(default=None, max_length=64)
    #: ``true`` (default) answers what would close and writes nothing.
    dry_run: bool = True
    #: #4283: also decide the ``stale_asset`` signals that opened no case (``to_validate``, ``watchlist``)
    #: when the filter takes ``stale_asset`` and names no case; ``signal_cursor`` continues that walk.
    include_caseless_signals: bool = True
    signal_cursor: str | None = Field(default=None, max_length=64)
    #: #4308: also relabel the signals an earlier re-scope withdrew or released with the old day count
    #: and threshold (one-shot, follows ``dry_run``).
    relabel_withdrawn: bool = False


@router.post("/rescope")
async def rescope_ctem_cases(
    body: CaseRescope,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Decide again the members of open cases against today's profile and inventory (#4181).

    Administrators, ``dry_run`` by default. A case whose every member no longer holds (a
    ``stale_asset`` record or host seen within ``stale_after_days``) resolves ``not_relevant``,
    its gates and timers cancelled. One kept open by another member closes the members a fact of their
    source ended (#6854). Answers ``matched``, ``would_close`` / ``closed``, ``would_close_members`` /
    ``members_closed``, ``kept_open`` with reasons and paths, and ``next_cursor`` within a 60-second budget.
    #4283: with ``stale_asset`` in the filter and no case named, ``caseless_signals`` answers the
    ``to_validate`` / ``watchlist`` signals withdrawn (``threshold_rescoped``) or kept, with its own
    ``next_cursor`` (sent back as ``signal_cursor``).
    """
    _require_xtm_one()
    from app.services.ctem.cases import case_rescope as rescope
    from app.services.ctem.cases import case_rescope_run
    from app.services.ctem.cases import stale_signal_rescope as caseless

    organization_id = await _organization_id(db)
    try:
        signals = (
            await caseless.rescope_signals(
                db,
                organization_id=organization_id,
                dry_run=body.dry_run,
                cursor=body.signal_cursor,
                seconds=rescope.DEADLINE_SECONDS / 2,
            )
            if body.include_caseless_signals and caseless.wanted(body.trigger_path, body.case_ids)
            else None
        )
        relabelled = (
            await caseless.relabel_withdrawn(db, organization_id=organization_id, dry_run=body.dry_run)
            if body.relabel_withdrawn
            else None
        )
        result = await case_rescope_run.rescope(
            db,
            organization_id=organization_id,
            trigger_paths=body.trigger_path,
            states=list(body.states),
            case_ids=body.case_ids,
            dry_run=body.dry_run,
            cursor=body.cursor,
            reason=body.reason,
            actor=str(admin.id),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # A dry run rolled back inside the service, so the commit is a no-op there; committing on
    # every path keeps the writes of a real run committed before the response is built.
    await db.commit()
    pending = result.pop("pending", None)
    if pending is not None and not body.dry_run:
        await case_publish.publish_pending(pending)
    if signals is not None:
        result["caseless_signals"] = signals
    if relabelled is not None:
        result["relabelled_withdrawn"] = relabelled
    return result


class ThreatPackageRepair(BaseModel):
    #: ``true`` (default) answers what the repair would correct and writes nothing.
    dry_run: bool = True


@router.post("/threat-packages/repair")
async def repair_ctem_threat_packages(
    body: ThreatPackageRepair,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Correct the threat packages stored with a Grouping page whose Grouping is not live (#1547).

    One-off repair, administrators: each case's newest package recorded with a
    Grouping page is re-read in OpenCTI with the caller's own access; a Grouping
    inside an open draft gets the draft page, one found nowhere gets no page
    (both read ``drafted``). ``dry_run`` answers the count and the cases.
    """
    _require_xtm_one()
    from app.services.ctem.validation import threat_package_live as package_live

    result = await package_live.repair_stored_packages(
        db, await _organization_id(db), str(admin.id), dry_run=body.dry_run
    )
    # A dry run writes nothing, so the commit is a no-op there.
    await db.commit()
    return result


class FirstMeasurementRepair(BaseModel):
    #: ``true`` (default) answers how many cases the fold would merge and writes nothing.
    dry_run: bool = True
    vertical: str | None = None


#: Most fold passes one repair call runs (each folds up to ``FIRST_MEASUREMENT_MERGE_BATCH`` cases).
FIRST_MEASUREMENT_REPAIR_PASSES = 20


@router.post("/first-measurements/repair")
async def repair_ctem_first_measurements(
    body: FirstMeasurementRepair,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Fold the open first-measurement cases into one case per group now (#3202 reopened).

    One-off repair, administrators: the fold the sweep runs
    (``first_measurement_merge.merge_first_measurement_cases``), pass after pass under the vertical's
    writer lock, so a board filled by a resync is cleaned without a purge. Only untouched
    cases fold (per-asset cases, or roll-ups still ``new`` with no ticket); a case a person
    triaged is kept. ``dry_run`` answers the counts and writes nothing.
    """
    _require_xtm_one()
    from sqlalchemy import select

    from app.models.ctem_case import OPEN_STATES, CtemCase
    from app.services.ctem.cases import case_opening, first_measurement, first_measurement_merge

    vertical = normalize_vertical(body.vertical or getattr(admin, "ctem_vertical", None))

    async def first_measurement_cases() -> int:
        rows = await db.execute(
            select(CtemCase).where(
                CtemCase.vertical == vertical,
                CtemCase.state.in_(OPEN_STATES),
                CtemCase.trigger_path == "control_decay",
            )
        )
        return sum(1 for c in rows.scalars() if first_measurement.is_first_measurement_case(c))

    await case_opening.hold_vertical_lock(db, vertical)
    before = await first_measurement_cases()
    events = pending_events.PendingEvents()
    merged = 0
    for _ in range(FIRST_MEASUREMENT_REPAIR_PASSES):
        folded = await first_measurement_merge.merge_first_measurement_cases(db, vertical=vertical, events=events)
        await db.flush()
        merged += folded
        if not folded:
            break
    after = await first_measurement_cases()
    if body.dry_run:
        # The fold ran in this transaction only: rolled back, nothing written, no event published.
        await db.rollback()
    else:
        await db.commit()
        await case_publish.publish_pending(events)
    return {"vertical": vertical, "dry_run": body.dry_run, "before": before, "merged": merged, "after": after}


#: One on-demand recompute per user per window (design section 4.3).
RECOMPUTE_WINDOW_SECONDS = 60


@router.post("/recompute")
async def recompute_ctem_cases(
    vertical: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Merge the open issues the caller sees into the shared cases now (one per minute per user).

    Internal since the cases recompute by themselves (s.4.3): no screen calls it;
    agents and administrators may.

    Reads OpenCTI and OpenAEV with the caller's own credentials (#11613): adds
    and reopens what the caller sees open, resolves only what the caller's read
    confirms closed, so any user may run it and a narrower view closes
    nothing. A product that cannot answer makes the recompute write nothing
    (``applied`` false and the product named in ``missing``).
    """
    _require_xtm_one()
    vertical = normalize_vertical(vertical or getattr(user, "ctem_vertical", None))
    organization_id = await _organization_id(db)
    if not await recompute_slot(str(user.id), vertical):
        raise HTTPException(status_code=429, detail="One recompute per minute: try again shortly")
    from app.services.ctem.cases import cases_refresh as refresh

    answer = await refresh.recompute_as(db, organization_id=organization_id, user_id=str(user.id), vertical=vertical)
    if answer.get("busy"):
        # One recompute at a time per organization (#1953): never a second one queued behind it.
        raise HTTPException(status_code=409, detail="A recompute of the cases is already running: try again shortly")
    return answer


async def recompute_slot(user_id: str, vertical: str) -> bool:
    """Take the per-user recompute slot; True when free (or Redis is unavailable)."""
    try:
        client = await redis_client()
        return bool(
            await client.set(f"ctem:cases:recompute:{user_id}:{vertical}", "1", nx=True, ex=RECOMPUTE_WINDOW_SECONDS)
        )
    except Exception:  # no Redis: the endpoint stays usable, only unthrottled
        return True


@router.get("/measures")
async def ctem_loop_measures(
    response: Response,
    vertical: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """How fast the loop runs on the cases the caller sees (CTEM-30, #937): signal to case, to
    validation, to decision, to passing re-test, and the share of resolved cases closed on proof.

    Read from the case history and the origin signals the caller may read; a
    measure with no sample is ``null`` with a count of 0, never 0 hours. The
    ``Server-Timing`` header names the time of each read (#3164). Requests of one viewer that overlap
    share one build (#7315).
    """
    _require_xtm_one()
    phases = view_of.start_timing()
    vertical = normalize_vertical(vertical or getattr(user, "ctem_vertical", None))
    primary = await get_primary(db)
    if primary is None:
        return {"vertical": vertical, "measures": measures.summarize([], {}, {})}
    # The person's right is read on each request, never shared.
    reader = await ctem_access.signal_reader(db, user)
    organization_id, viewer = primary.id, str(user.id)
    body = await _shared_body(
        db,
        ("measures", organization_id, viewer, vertical, reader),
        lambda own: _measures_body(own, organization_id, viewer, vertical, reader),
    )
    response.headers["Server-Timing"] = view_of.server_timing(phases)
    return body


#: #7315: the overview and measures builds in flight on this worker, by route, organization, viewer and vertical.
_shared_bodies: SharedReads[tuple[Any, ...], dict[str, Any]] = SharedReads()


async def _shared_body(
    db: AsyncSession, key: tuple[Any, ...], build: Callable[[AsyncSession], Awaitable[dict[str, Any]]]
) -> dict[str, Any]:
    """The answer of *build*, shared by the requests of *key* that overlap, at most :data:`WHOLE_READS_AT_ONCE` at once."""

    async def own() -> dict[str, Any]:
        async with _whole_read_slots, detail_session() as session:
            return await build(session)

    # No pooled connection is held while the build runs or waits for its slot: the builds need them.
    await release_db_connection_before_loop(db)
    if _shared_bodies.joins(key):
        view_of.mark("build", "shared")
    return await _shared_bodies.read(key, own)


async def _measures_body(
    db: AsyncSession, organization_id: uuid.UUID, viewer: str, vertical: str, reader: str | None
) -> dict[str, Any]:
    async with view_of.timed("cases"):
        cases = await store.list_cases(db, organization_id=organization_id, vertical=vertical)
    view = await list_view(db, viewer, vertical)
    # Visibility only (#3164): the list row of each case was built and thrown away here.
    with view_of.timed_sync("visible"):
        seen = [case for case, rows in cases if view_of.visible_members(rows, view)]
    ids = [case.id for case in seen]
    async with view_of.timed("history"):
        events = await store.measure_events_of(db, ids)
    async with view_of.timed("observed"):
        observed = await signal_store.observed_by_case(db, ids, organization_id=organization_id, recorded_by=reader)
    with view_of.timed_sync("summarize"):
        return {"vertical": vertical, "measures": measures.summarize(seen, events, observed)}


@router.get("/overview")
async def ctem_cases_overview(
    vertical: str | None = Query(default=None),
    *,
    response: Response,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The cases in motion for the command center and the stage pages (#1621): counts by status,
    open and waiting per CTEM phase with the five that need attention first, the decisions waiting
    (the oldest one), and the funnel step (OpenCTI vulnerabilities carried by an open case).

    Same visibility as the list, so each count equals the list it links to. One read of the
    cases, one of the viewer's view and one of the history of every visible case, shared by the
    requests of one viewer that overlap (#7315).
    """
    _require_xtm_one()
    phases = view_of.start_timing()
    vertical = normalize_vertical(vertical or getattr(user, "ctem_vertical", None))
    primary = await get_primary(db)
    if primary is None:
        return {"vertical": vertical, **overview.empty()}
    organization_id, viewer = primary.id, str(user.id)
    body = await _shared_body(
        db,
        ("overview", organization_id, viewer, vertical),
        lambda own: _overview_body(own, organization_id, viewer, vertical, phases),
    )
    response.headers["Server-Timing"] = view_of.server_timing(phases)
    return body


async def _overview_body(
    db: AsyncSession, organization_id: uuid.UUID, viewer: str, vertical: str, phases: dict[str, float]
) -> dict[str, Any]:
    async with view_of.timed("cases"):
        cases = await store.list_cases(db, organization_id=organization_id, vertical=vertical)
    # The list's view (#2232): an older view while the new one builds, a build another pod holds
    # awaited within the short wait, a 503 only when the viewer has no view at all.
    view = await list_view(db, viewer, vertical)
    seen = [case.id for case, rows in cases if view_of.visible_members(rows, view)]
    async with view_of.timed("history"):
        # The columns a position is read from (#4152): whole event rows of every visible case,
        # their evidences and device snapshots included, were loaded on the loop here.
        history = await store.position_events_of(db, seen)
    with view_of.timed_sync("build"):
        body = {"vertical": vertical, **overview.build(cases, view, history)}
    # The same phases in the logs (#4152), as the list page: the overview is read from them, one line a build.
    logger.info("CTEM cases: overview of %s: %s (%d cases)", viewer, view_of.server_timing(phases), len(seen))
    return body


class CaseOpening(BaseModel):
    """Turn CTEM case opening on or off (#1951)."""

    on: bool
    vertical: str | None = None


@router.get("/opening")
async def get_ctem_case_opening(
    vertical: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Whether case opening runs, and how many confirmed signals wait for their case (#1951).

    Answers ``{vertical, on, waiting}`` to anyone who reads CTEM cases.
    """
    _require_xtm_one()
    from app.services.ctem.cases import case_opening

    return await case_opening.state(db, normalize_vertical(vertical))


@router.put("/opening")
async def put_ctem_case_opening(
    body: CaseOpening,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Pause or resume case opening, administrators only (#1951).

    Off: no path opens a case; confirmed signals wait. On: a background drain opens the
    cases of every waiting signal at once. One audit row and one
    ``ctem_case.opening_changed`` event per change; the same value again changes nothing.
    Answers ``{vertical, on, waiting, changed, draining}``.
    """
    _require_xtm_one()
    from app.services.ctem.cases import case_opening
    from app.services.platform_events import publish

    vertical = normalize_vertical(body.vertical)
    changed = await case_opening.set_opening(db, vertical=vertical, on=body.on, actor=admin)
    await db.commit()
    current = await case_opening.state(db, vertical)
    if changed:
        await publish(
            case_opening.OPENING_CHANGED,
            case_opening.event_data(vertical, body.on, admin, current["waiting"]),
        )
    draining = bool(body.on and current["waiting"])
    if draining:
        case_opening.start_drain(vertical)
    return {**current, "changed": changed, "draining": draining}


@router.get("/consistency")
async def get_ctem_case_consistency(
    limit: int = Query(default=500, ge=1, le=2000),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Read-only consistency report of the cases' asset tables, administrators only (#6338).

    Counts the cases and rows whose state contradicts their own inputs (sources, versions, retests, and since
    #6581 the checks of the cases no version closes) and
    the resolved cases a source still reports open, with the breakdown per contradiction and a few case
    ids each; nothing is written. Run before and after a deploy to compare.
    """
    _require_xtm_one()
    from app.services.ctem.reporting import case_consistency as consistency

    primary = await get_primary(db)
    return await consistency.report(db, organization_id=primary.id if primary is not None else None, limit=limit)


@router.get("/routing")
async def get_ctem_case_routing(
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """How open cases get their owner (#4963), read by every person with a CTEM right (the router's
    dependency; #5131: CTEM > Cases > Configuration is read-only for non-administrators, the write
    stays administrators only): the default case owner and its seed, the decide groups and the count
    of open cases routed by each step.

    Answers ``{default_owner, seed, decide_groups, open, counts}``; ``counts`` keys are
    ``asset_group``, ``primary_asset``, ``default``, ``decider``, ``person`` and ``other``.
    """
    _require_xtm_one()
    from app.services.ctem.cases import case_owner as owner_of

    primary = await get_primary(db)
    return await owner_of.routing_overview(db, primary.id if primary is not None else None)


@router.get("/pqc-compliance")
async def ctem_pqc_compliance(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Post-quantum compliance (#3975): each dated requirement (CNSA 2.0, NIST IR 8547, NIST SP
    800-52, Chrome's P-256 authorities) with its status, the open endpoints it covers and the
    readiness groups and cases behind them, read from the readiness signals and the measured
    ``tls-pqc`` verdicts. A read: no model call, no write.
    """
    _require_xtm_one()
    from app.services.ctem.surface import pqc_compliance as compliance

    primary = await get_primary(db)
    if primary is None:
        # No organization context (optional, #5020): no readiness signal yet, every requirement unmeasured.
        return compliance.public({**compliance.build([], {}, now=datetime.now(UTC)), "group_rows": []})
    organization_id = primary.id
    reader = await ctem_access.signal_reader(db, user)
    return compliance.public(await compliance.read(db, organization_id, recorded_by=reader))


@router.get("/pqc-compliance/evidence")
async def ctem_pqc_compliance_evidence(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    """The audit export of the post-quantum compliance view (#3975), as a JSON download: the view,
    the listed endpoint verdicts of every readiness group, the measured ``tls-pqc`` verdicts and
    the history of every covering case.
    """
    _require_xtm_one()
    import json

    from app.core.utils import build_content_disposition
    from app.services.ctem.surface import pqc_compliance as compliance

    organization_id = await _organization_id(db)
    reader = await ctem_access.signal_reader(db, user)
    body = await compliance.evidence_export(db, organization_id, recorded_by=reader)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M")
    return Response(
        content=json.dumps(body, indent=2, default=str),
        media_type="application/json",
        headers={"Content-Disposition": build_content_disposition(f"pqc-compliance-evidence-{stamp}.json")},
    )


@router.get("/{case_id}")
async def get_ctem_case(
    case_id: uuid.UUID,
    response: Response,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    kept_devices: bool = False,
) -> dict[str, Any]:
    """One case as the caller sees it: its fix, their visible issues, Restricted rows, its history.

    The ``Server-Timing`` header names the time of each phase and whether the
    viewer's view came from the cache (#1986).

    ``kept_devices`` (the case page, #6303) answers the device list last read, dated in ``device_list``, and
    reads it again behind. Without it the devices are read live.
    """
    _require_xtm_one()
    started = time.perf_counter()
    phases = view_of.start_timing()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    async with view_of.timed("case"):
        shown = await visible_case(db, case_id, str(user.id), vertical, read_only=True)
    # A demo copy is read by administrators alone, as it is listed to them alone (#3475).
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    (case, _, events), rendered = shown
    async with view_of.timed("details"):
        # #6303: the decision cards and the decision route need none of the details: read beside them, never
        # after them, one statement after the other (1.3 to 2.0 s of a cached open on ctem.one, where a
        # statement costs a pod about 20 ms).
        # What the viewer may read is asked once for the whole page, on the request's session, which the trail uses next.
        viewer = asyncio.create_task(_viewer_scope(db, user))
        trail, inventory, loop, (scopes, ticketing_of), decisions, (route, waits) = await asyncio.gather(
            _trail_of(db, case, rendered, user.id, viewer),
            _kept_inventory_of(case, rendered, events, user.id, started)
            if kept_devices
            else _inventory_of(case, rendered, events),
            _loop_of(case, rendered, events),
            _settings_of(case, rendered),
            _decisions_of(case, user.id, viewer),
            _route_and_waits_of(case, events),
        )
    body = {**rendered, **trail, **inventory, **loop, **ticketing_of, **route}
    # #6303: what runs once every detail is in had no phase, up to 1.2 s of an open that no line named.
    async with view_of.timed("assembly"):
        await _assembled(db, case, body, scopes=scopes, decisions=decisions, waits=waits, events=events)
    timing = view_of.server_timing(phases)
    response.headers["Server-Timing"] = timing
    # #6303: the same phases in the logs, as the list writes its own: a slow open names its phase, and what the
    # phase sent to the database.
    logger.info("CTEM cases: case page of %s: %s; database: %s", case.id, timing, view_of.database_text(phases))
    # #7475: the device table and the versions name the checks they read; the ones this viewer cannot read are not named.
    return validation_steps.without_records(body, case, rendered)


async def _assembled(
    db: AsyncSession,
    case: Any,
    body: dict[str, Any],
    *,
    scopes: dict[str, Any] | None,
    decisions: list[dict[str, Any]],
    waits: case_waits.WaitReads,
    events: list[Any],
) -> None:
    """What the case page reads and derives once every detail of *body* is in (in place)."""
    # #6338: the head counts the devices a source still reports open from the table's rows, on every case,
    # so "open at source" says one number on the page; the member issues' own count stays served apart.
    from app.services.ctem.cases.case_asset_table import with_head_counts

    with_head_counts(body)
    # #4827, #6705: the inventory's and the findings' versions clear their devices, by the list's own function.
    # #6303: the kept device list carries its own outcome; a page whose list is pending never waits for this one.
    async with view_of.timed("versions-unverified"):
        await version_match.reconcile_rows_unverified(
            db, [body], budget=0 if "device_list" in body else version_match.CASE_READ_BUDGET_SECONDS
        )
    # The scopes a validation offers, with their counts, as get_ctem_case answers them (#3052).
    body["validation_scopes"] = scopes
    # The detection rules the detection desk drafted, from the whole history (#5194): the case page
    # lists them and opens each in the artifact dialog, read by the case's readers only.
    gaps = view_of.detection_gaps_of(events)
    body["detection_rules"] = view_of.detection_rules_of(gaps)
    # The techniques a simulated attack ran undetected, still unanswered: a why-now reason of the header (#5284).
    body["detection_gaps_open"] = view_of.open_detection_gap_count(gaps)
    # #5740: every open decision card of the case keyed outside ``ctem:<x>:<case id>`` (an execution fault, a PIR
    # desk card, a detection gap card, a rule's production change), the readers ``pending_decisions`` merges, with
    # the viewer's visibility; an answered card stays listed, being applied, until its item is done or cancelled.
    # With no gate waited, ``waiting_on`` names the cards still waiting for a person.
    from app.services.ctem.decisions import gate_order as ctem_gate_order

    body["case_decisions"] = decisions
    body["waiting_on"] = ctem_gate_order.decisions_wait(body.get("waiting_on"), decisions, case.owner_user_id)
    # The list's own reading of what the case waits on (#7226): a card the viewer may not read is said, never named.
    body["waits_on"] = case_waits.reading(body, waits, datetime.now(UTC))


@router.get("/{case_id}/findings")
async def get_ctem_case_findings(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The exposure findings of one case (#5596): the findings whose signal joined it, each with the inventory
    asset it sits on; open first, newest sighting first. Read by the case's readers only (its page's 404 else)."""
    from app.services import exposure_findings
    from app.services.exposure_finding_page import with_pages

    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    shown = await visible_case(db, case_id, str(user.id), vertical, read_only=True)
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    case = shown[0][0]
    page = await exposure_findings.findings_of_case(db, case.organization_id, case.id)
    return {**page, "findings": await with_pages(db, page["findings"])}


async def _case_chat_target(db: AsyncSession, case_id: uuid.UUID, user: User) -> tuple[Any, CaseChatTarget]:
    """The case the caller sees (else the page's 404) and who a chat about it opens with (#4629)."""
    from app.services.ctem.reporting import case_chat

    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    shown = await visible_case(db, case_id, str(user.id), vertical, read_only=True)
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    case = shown[0][0]
    owner = await case_routing.owner_view(db, case)
    return case, await case_chat.chat_target(db, user, owner)


@router.get("/{case_id}/chat")
async def get_ctem_case_chat(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Who a chat about the case opens with (#4629): the owning fleet's orchestrator, or why none can.

    ``reason`` is one of ``case_chat.REASONS`` when ``available`` is false.
    """
    _case, target = await _case_chat_target(db, case_id, user)
    answer: dict[str, Any] = target.as_dict()
    return answer


@router.post("/{case_id}/chat")
async def start_ctem_case_chat(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Start a conversation about the case with the agent that runs it (#4629).

    The conversation is the caller's own, with the owning fleet's orchestrator,
    bound to the case (``Conversation.ctem_case_id``): every turn carries the
    case as the caller sees it then. Nothing is sent for the caller. 404 on a
    case they do not see; 409 with the reason when no agent can take the chat;
    the chat gate answers its own refusal.
    """
    from app.api.deps import require_chat_enabled
    from app.api.v1 import chat as chat_api
    from app.models.chat import Conversation

    case, target = await _case_chat_target(db, case_id, user)
    if target.reason is not None:
        raise HTTPException(status_code=409, detail=target.reason)
    await require_chat_enabled(db)
    title = str(getattr(case, "title", "") or "").strip()[:200] or None
    created = await chat_api.create_conversation(
        body=chat_api.ConversationCreate(agent_id=target.agent_id, title=title),
        user=user,
        db=db,
        _chat_gate=None,
    )
    conv = await db.get(Conversation, uuid.UUID(created.id))
    if conv is None:  # created on this session a moment ago
        raise HTTPException(status_code=500, detail="Conversation not created")
    conv.ctem_case_id = case.id
    await db.commit()
    return {**target.as_dict(), "conversation_id": created.id}


#: The session the case page's independent detail reads open (#1986): each group of reads runs on
#: its own connection, concurrently with the others, instead of one after the other on the request's.
detail_session = async_session


#: What a person reads, asked once per page: the workspace ids, then the group ids (#6303).
ViewerScope = tuple[list[uuid.UUID], list[str]]


async def _viewer_scope(db: AsyncSession, user: User) -> ViewerScope:
    async with view_of.timed("viewer"):
        return await viewer_scope(db, user)


async def _decisions_of(case: Any, viewer_id: uuid.UUID, viewer: asyncio.Task[ViewerScope]) -> list[dict[str, Any]]:
    """The case's open decision cards the viewer reads (#5740), on a session of their own."""
    from app.services.ctem.decisions import gate_order as ctem_gate_order

    readable, _ = await viewer
    async with view_of.timed("decisions"):
        return await ctem_gate_order.case_decisions(
            str(case.id),
            user_id=str(viewer_id),
            state=case.state,
            fixed_version=getattr(case, "fixed_version", None),
            readable=readable,
        )


async def _route_and_waits_of(case: Any, events: list[Any]) -> tuple[dict[str, Any], case_waits.WaitReads]:
    """Who the case's decision cards go to, and whether its owner cannot decide (#5151), then the store's part
    of what the case waits on (#7226), one after the other on one session of their own."""
    from app.services.ctem.cases import decision_route
    from app.services.ctem.decisions import decision_routing

    async with view_of.timed("decision-route"), detail_session() as db:
        route = await decision_route.route_decision(db, case)
        waiting = [case.id] if case.state in OPEN_STATES else []
        waits = await case_waits.read(db, waiting, case.organization_id, own_session=True)
    return {
        "decision_route": {"via": route.via, "recipient": route.recipient},
        decision_routing.OWNER_CANNOT_DECIDE: route.owner_cannot_decide,
        "owner_pinned": decision_routing.owner_pinned(events),
    }, waits


async def _loop_of(case: Any, rendered: dict[str, Any], events: list[Any]) -> dict[str, Any]:
    """Who runs the case and what it waits on there, on one session: the fleet that owns it (#1390), its catch-up
    place or spent asks (#2811), its armed reminder (#4309), the last check a person asked for (#7377).

    The fleets are read once for the three that need them (#6303).
    """
    from app.services.ctem.cases import case_check

    asked = {key: rendered.get(key) for key in ("id", "state", "sla_due_at")}
    row = dict(asked)
    async with detail_session() as db:
        async with view_of.timed("fleets"):
            fleets = await case_routing.case_fleets(db)
            # {slug, name, active}; active false = no active fleet owns it.
            owner = await case_routing.owner_view(db, case, fleets)
        async with view_of.timed("catch-up"):
            row.update(await case_routing.catch_up_of_case(db, case, events, fleets))
        async with view_of.timed("next-check"):
            await case_stall.with_next_check(db, [row])
        async with view_of.timed("check"):
            check = await case_check.check_view(db, case, events, datetime.now(UTC), fleets)
    return {"owner_fleet": owner, "check": check, **{k: v for k, v in row.items() if k not in asked}}


async def _trail_of(
    db: AsyncSession, case: Any, rendered: dict[str, Any], viewer_id: uuid.UUID, viewer: asyncio.Task[ViewerScope]
) -> dict[str, Any]:
    """The audit trail and the decision records, on the request's session (the records extend the trail)."""
    from app.services.ctem.cases import open_gates

    readable, group_ids = await viewer
    async with view_of.timed("details-trail"):
        case_id, history = str(case.id), rendered.get("history") or []
        # The case's open decision keys, read once for both lists of records (#3164).
        open_keys = await open_gates.open_gate_item_keys(db, case_id)
        cards = await case_gates_view.read_cards(
            db, case_id, viewer_id=viewer_id, open_keys=open_keys, readable=readable
        )
        # Every name of the trail and of the records, in one read (#6303).
        named = case_audit_view.refs(history).add(case_gates_view.refs(cards, history))
        names = await case_names.read(db, named, viewer_id=viewer_id, group_ids=group_ids)
        # The audit trail (#1490): each event with its CTEM phase, autonomy class and actor, and the phases.
        audit = case_audit_view.audit_trail(history, names)
        # One resolved decision record per gate (#1518): the decision row joined with the gate events;
        # the waiting gate events of the history carry the same record in ``answer``.
        gate_records = case_gates_view.gate_records(case_id, audit["history"], cards, names, open_keys)
        # The open decisions keyed outside the gate catalog (#2782): drawn with the same card, never twice.
        others = case_gates_view.other_decisions(case_id, cards, names)
    return {**audit, "gates": gate_records, "other_decisions": others}


async def _running_versions_of(case: Any) -> dict[str, Any] | None:
    async with view_of.timed("inventory-versions"):
        return await version_match.shared_for_case(case)


#: The asset count a device read rewrites on the case head (``case_version_history.with_live_asset_count``).
_COUNT_KEYS = ("asset_count", "asset_count_source", "asset_count_as_of")


async def _devices_live(case: Any, rendered: dict[str, Any], marks: dict[str, Any] | None) -> dict[str, Any]:
    """Everything the device read of a case answers, for ``kept_devices`` (#6303).

    It may outlive the request that started it: *case* is a snapshot, *rendered* its own copy, every session its own.
    """
    phases = view_of.start_timing()
    row: dict[str, Any] = {"id": str(case.id), **({version_missing.MARKS: marks} if marks else {})}

    async def unverified() -> None:
        async with view_of.timed("versions-unverified"), detail_session() as db:
            await version_match.reconcile_rows_unverified(db, [row], budget=version_match.CASE_READ_BUDGET_SECONDS)

    inventory, _ = await asyncio.gather(_inventory_of(case, rendered, []), unverified())
    logger.info(
        "CTEM cases: device list of %s: %s; database: %s",
        case.id,
        view_of.server_timing(phases),
        view_of.database_text(phases),
    )
    return {
        "inventory": inventory,
        # The assets given to the issues that name none (#2047), put on the issues as they are read now.
        "running_names": next(
            (
                i["assets"]
                for i in rendered.get("issues") or []
                if i.get("assets_from") == case_versions.ASSETS_FROM_INVENTORY
            ),
            [],
        ),
        "count": {key: rendered.get(key) for key in _COUNT_KEYS},
        "unverified": {key: value for key, value in row.items() if key != "id"},
    }


async def _kept_inventory_of(
    case: Any, rendered: dict[str, Any], events: list[Any], viewer_id: uuid.UUID, started: float
) -> dict[str, Any]:
    """:func:`_inventory_of` from the device list kept for this viewer's view of the case (#6303), dated."""
    want = kept_devices_store.wanted(case, rendered, events, viewer_id)
    marks = copy.deepcopy(rendered.get(version_missing.MARKS))
    snapshot = SimpleNamespace(**{c.key: getattr(case, c.key) for c in inspect(type(case)).column_attrs})
    source = dict(rendered)
    spent = time.perf_counter() - started
    async with view_of.timed("details-inventory"):
        answer, status = await kept_devices_store.read(
            want,
            lambda: _devices_live(snapshot, source, marks),
            budget=max(kept_devices_store.MIN_WAIT_SECONDS, kept_devices_store.FIRST_READ_BUDGET_SECONDS - spent),
        )
    if answer is None:
        return {"device_list": status, "assets": [dict(a) for a in rendered.get("assets") or []]}
    issues = [dict(i) for i in rendered.get("issues") or []]
    case_versions.attribute_assets(issues, answer["running_names"])
    rendered["issues"] = issues
    if answer["count"]["asset_count_source"] == "inventory" and rendered.get("asset_count_source") != "issues":
        rendered.update(answer["count"])
        rendered.pop("asset_count_reason", None)
    if answer["unverified"]:
        rendered.pop(version_missing.MARKS, None)
        rendered.update(answer["unverified"])
    inventory = answer["inventory"]
    # The versions' history is the case's own events, read now.
    running = _with_history(inventory["running_versions"], events)
    return {**inventory, "running_versions": running, "device_list": status}


async def _inventory_of(case: Any, rendered: dict[str, Any], events: list[Any]) -> dict[str, Any]:
    """The inventory reads of the case, on a session of their own."""
    async with view_of.timed("details-inventory"), detail_session() as db:
        # #2047: an upgrade case issue whose source names no host lists the assets running the product.
        async with view_of.timed("inventory-names"):
            rendered["issues"] = await case_versions.with_running_assets(db, case, rendered.get("issues") or [])
        # #6303: the inventory answer the list reads share (per case version, one read in flight per worker,
        # its own session), never a second read of the same inventory on this request's connection. It runs
        # while this connection reads the affected assets, which need nothing of its answer.
        running_read = asyncio.create_task(_running_versions_of(case))
        # Copies (a cached view is never changed in place) of the issue-named assets, enriched in the
        # same lookups as the affected assets (#6307: the agents' case read builds the same input).
        from app.services.ctem.cases import case_asset_table as ctem_case_asset_table

        assets = [dict(a) for a in rendered.get("assets") or []]
        try:
            async with view_of.timed("inventory-affected"):
                affected = await ctem_case_asset_table.affected_for_case(db, case, rendered, also=assets)
            running = await running_read
        finally:
            running_read.cancel()
        # The asset count agrees with the running versions this read serves (#2225).
        version_history.with_live_asset_count(rendered, running, at=datetime.now(UTC))
        # #4417: a host several inventory assets carry is held, never listed as not in the inventory.
        not_held = await case_assets.drop_ambiguous_names(
            db, getattr(case, "organization_id", None), rendered.get("assets_not_in_inventory")
        )
        crypto = await _crypto_of(db, case, assets, rendered)
        # #6307: one row per asset (inventory version, live state per source) and the signals per source, read
        # with a fixed number of statements whatever the case holds; the page's single table and short provenance.
        async with view_of.timed("inventory-table"):
            table = await ctem_case_asset_table.read(
                db, case, affected, sources_unread=rendered.get("details_unavailable") or ()
            )
        return {
            **table,
            # The cryptographic components the inventories stored on a post-quantum case's assets (#3976).
            "crypto": crypto,
            "assets": assets,
            "assets_not_in_inventory": not_held,
            # The versions the case's product runs on the assets (#1252), never a typed software version.
            # With what a conclusive check read on the hosts (#2980), as the agent read serves it.
            "running_versions": _with_history(
                version_match.with_validated_versions(
                    running,
                    case.validations,
                    remediation_kind=case.remediation_kind,
                    table=table["asset_table"],
                ),
                events,
            ),
            "affected_assets": affected,
        }


#: The remediation kind of a post-quantum readiness case (ctem_pqc_readiness.ReadinessGroup.evidence).
CRYPTO_CASE_KIND = "migrate_cryptography"


async def _crypto_of(
    db: AsyncSession, case: Any, assets: list[dict[str, Any]], rendered: dict[str, Any]
) -> dict[str, Any] | None:
    """The stored crypto components of a post-quantum case's visible assets, else ``None`` (#3976 slice 5b).

    Read on the assets the viewer's visible issues name and the hosts their evidence named,
    never on a restricted row; an unreadable store answers ``None`` and the case still reads.
    """
    if getattr(case, "remediation_kind", None) != CRYPTO_CASE_KIND:
        return None
    from app.services.ctem.surface import crypto_store

    names = [a.get("name") for a in assets] + list(rendered.get("assets_not_in_inventory") or [])
    return await crypto_store.components_for_case(db, getattr(case, "organization_id", None), names)


async def _settings_of(case: Any, rendered: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The validation scopes of the case (#3052), then what the page adds to its body: the ticketing target, the
    cases on the same flaw and the PIRs; on one session, beside the other details (#3164).

    The scopes read the case's own assets (``rendered``), never the copies the inventory read enriches:
    only their count matters, and the inventory read never adds or removes one.
    """
    from app.services.ctem.ticketing import ticket_behaviors
    from app.services.ctem.validation import validation_scopes as ctem_validation_scopes
    from app.services.organization.profile import fields_profile

    async with detail_session() as db:
        async with view_of.timed("details-settings"):
            # #6303: the settings the page shows, never the whole profile (11 statements, read twice).
            profile = await fields_profile(db, case.organization_id, ctem_validation_scopes.PROFILE_FIELDS)
            configured = (
                profile is not None
                and ticket_behaviors.of_rows(await ticket_behaviors.rows(db, case.organization_id)).any_configured
            )
            # #7356: the open cases that fix one of its CVEs with another update, on another product line.
            same_flaw = await named_updates.same_flaw_cases(db, case)
        # The decisive PIR of the relevance panel, named, its empty policy fields flagged (#5355), and the PIR
        # match its signals were opened on (#6024): the header names it before any scoping verdict.
        pir: dict[str, Any] = {"scoping": rendered.get("scoping")}
        async with view_of.timed("pir"):
            await view_of.with_case_pir(db, pir, case)
        # Last: a scope read that fails ends this session's transaction.
        async with view_of.timed("details-scopes"):
            scopes = await ctem_validation_scopes.for_page(db, case, rendered, profile)
    body = {"ticketing": ticketing.target_of(configured), "same_flaw_cases": same_flaw}
    return scopes, {**body, "opening_pir": pir["opening_pir"]}


@router.delete("/{case_id}")
async def delete_ctem_case(
    case_id: uuid.UUID,
    dry_run: bool = Query(default=False),
    reason: str | None = Query(default=None, max_length=500),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Delete one case, administrators only (#1723), as ``bulk-delete`` does; 404 when unknown."""
    _require_xtm_one()
    from app.services.ctem.cases import case_delete

    cases, _unknown = await case_delete.select_cases(db, organization_id=await _organization_id(db), case_ids=[case_id])
    if not cases:
        raise HTTPException(status_code=404, detail="Case not found")
    return await _delete(db, admin, cases, reason, dry_run)


class CaseClone(BaseModel):
    """A demo copy of a case (#3475): ``demo`` must be true (the only copy there is), ``title`` optional."""

    demo: bool = True
    title: str | None = Field(default=None, max_length=300)
    #: #3517: start the copy on this gate pending (scoping, mobilize or validation), with its own card.
    reset_to_gate: str | None = Field(default=None, max_length=40)


@router.post("/{case_id}/clone")
async def clone_ctem_case(
    case_id: uuid.UUID,
    body: CaseClone,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    """Copy one case into a demo case, administrators only (#3475); the source is not changed."""
    _require_xtm_one()
    from app.services.ctem.cases import case_demo as ctem_case_demo

    if not body.demo:
        raise HTTPException(status_code=422, detail="Only a demo copy exists: demo must be true")
    found = await store.get_case(db, case_id, organization_id=await _organization_id(db))
    if found is None:
        raise HTTPException(status_code=404, detail="Case not found")
    try:
        clone = await ctem_case_demo.clone_case(
            db, found[0], actor=str(admin.id), title=body.title, reset_to_gate=body.reset_to_gate, user_id=admin.id
        )
    except ctem_case_demo.ResetGateError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ctem_case_demo.CloneBusyError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await db.commit()
    return {
        "id": str(clone.id),
        "source_id": str(case_id),
        "demo": True,
        "state": clone.state,
        "title": clone.title,
        "reset_to_gate": ctem_case_demo.reset_gate_key(body.reset_to_gate),
    }


@router.patch("/{case_id}")
async def update_ctem_case(
    case_id: uuid.UUID,
    body: CaseUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Change the owner, due date, a note or the state; 422 with the rule when it is refused."""
    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    shown = await visible_case(db, case_id, str(user.id), vertical, for_update=True)
    # A demo copy is written by administrators alone, as it is read by them alone (#3475).
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    (case, rows, _), _ = shown
    await require_acts_on(db, user, rows, vertical)
    # Start or a reassignment raises ctem_case.owner_changed after the commit (#4053).
    pending = pending_events.PendingEvents()
    try:
        await _apply_update(db, case, rows, body, user, vertical, pending)
    except rules.CaseRuleError as exc:
        raise HTTPException(status_code=422, detail=person_fix.refused_detail(exc)) from exc
    await db.commit()
    await case_publish.publish_pending(pending)
    refreshed = await visible_case(db, case_id, str(user.id), vertical)
    if refreshed is None:  # deleted by a concurrent writer between the commit and the read
        raise HTTPException(status_code=404, detail="Case not found")
    return refreshed[1]


@router.post("/{case_id}/check", status_code=202)
async def check_ctem_case_now(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    _agentic_gate: None = Depends(require_agentic_ai),
) -> dict[str, Any]:
    """Ask for a check of one open case now (#7377); answers the ``check`` of the case page.

    Same right as any other change of the case. 409 on a closed case, and when a check runs, one was asked in
    the last 10 minutes, or no active automation would hear it: never a silent no-op.
    """
    _require_xtm_one()
    from app.services.ctem.cases import case_check
    from app.services.ctem.scoping import case_history, loop_requests

    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    shown = await visible_case(db, case_id, str(user.id), vertical, for_update=True)
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    (case, rows, _), _ = shown
    await require_acts_on(db, user, rows, vertical)
    if case.state not in OPEN_STATES:
        raise HTTPException(status_code=409, detail=f"This case is closed ({case.state}): reopen it to check it again")
    now = datetime.now(UTC)
    history = (await case_history.events_of(db, [case.id])).get(case.id, [])
    unavailable = await case_check.unavailable_now(db, case, history, now)
    if unavailable is not None:
        raise HTTPException(status_code=409, detail=case_check.UNAVAILABLE_WORDS[unavailable["reason"]])
    pending = pending_events.PendingEvents()
    loop_requests.request_loop(db, pending, case, actor=str(user.id), reason="", history=history, now=now, check=True)
    await db.commit()
    await case_publish.publish_pending(pending)
    history = (await case_history.events_of(db, [case.id])).get(case.id, [])
    return await case_check.check_view(db, case, history, now)


@router.post("/{case_id}/validations")
async def record_ctem_case_validation(
    case_id: uuid.UUID,
    body: CaseValidation,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Record a validation reference on a case the caller sees (#857); a pass proves, a fail reopens.

    The case then carries a validation plan: it resolves only on a passing
    reference. Raises ``ctem_case.resolved`` or ``ctem_case.reopened`` after the commit.
    """
    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    shown = await visible_case(db, case_id, str(user.id), vertical, for_update=True)
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    (case, rows, _), _ = shown
    await require_acts_on(db, user, rows, vertical)
    pending = pending_events.PendingEvents()
    try:
        await validation_record.record_validation(
            db,
            case,
            provider=body.provider,
            kind=body.kind,
            ref=body.ref,
            result=body.result,
            mitigation_only=body.mitigation_only,
            note=body.note,
            run_order=body.run_order,
            evidence_type=body.evidence_type,
            source_mode=body.source_mode,
            observed_at=body.observed_at,
            actor=str(user.id),
            actor_kind="user",
            events=pending,
        )
    except rules.CaseRuleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await db.commit()
    await case_publish.publish_pending(pending)
    refreshed = await visible_case(db, case_id, str(user.id), vertical)
    if refreshed is None:
        raise HTTPException(status_code=404, detail="Case not found")
    return refreshed[1]


class CaseDataContextGroup(BaseModel):
    """The owner's values for one asset group (#3879): the suggestion, or what the owner typed."""

    group_id: str = Field(min_length=1, max_length=64)
    sensitivity_lifetime_years: float = Field(ge=0, le=100)
    decryption_horizon_years: float = Field(default=8, ge=0, le=100)
    classification: str | None = Field(default=None, max_length=200)


class CaseDataContextConfirm(BaseModel):
    """Confirm the data context of a post-quantum case: written to OpenCRQ only on this call (#3879)."""

    groups: list[CaseDataContextGroup] = Field(min_length=1, max_length=50)
    scenario_id: str = Field(default="", max_length=200)


async def _acted_case(db: AsyncSession, case_id: uuid.UUID, user: User) -> tuple[Any, str]:
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    shown = await visible_case(db, case_id, str(user.id), vertical, for_update=True)
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    (case, rows, _), _ = shown
    await require_acts_on(db, user, rows, vertical)
    return case, vertical


@router.post("/{case_id}/data-context/suggest")
async def suggest_ctem_case_data_context(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Read the data-security platforms the caller sees and record the suggestion per asset group (#3879).

    Read-only on the platform (Microsoft Purview); nothing is written to OpenCRQ. Without a
    connected platform the answer is ``no_provider`` and the case is unchanged.
    """
    from app.services.ctem.cases import data_context_loop as data_loop

    _require_xtm_one()
    case, _ = await _acted_case(db, case_id, user)
    result = await data_loop.suggest(db, case, user_id=str(user.id), actor=str(user.id))
    await db.commit()
    return result


@router.post("/{case_id}/data-context/confirm")
async def confirm_ctem_case_data_context(
    case_id: uuid.UUID,
    body: CaseDataContextConfirm,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The owner confirms the data context; only then is it written to the OpenCRQ scenario (#3879)."""
    from app.services.ctem.cases import data_context_loop as data_loop

    _require_xtm_one()
    case, _ = await _acted_case(db, case_id, user)
    try:
        result = await data_loop.confirm(
            db,
            case,
            [g.model_dump() for g in body.groups],
            user_id=str(user.id),
            actor=str(user.id),
            scenario_id=body.scenario_id,
        )
    except rules.CaseRuleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if result.get("status") == "error":
        await db.rollback()
        raise HTTPException(status_code=502, detail=f"OpenCRQ refused the write: {result.get('reason')}")
    await db.commit()
    return result


@router.post("/{case_id}/ticket/relink")
async def relink_ctem_case_ticket(
    case_id: uuid.UUID,
    body: CaseTicketRelink,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Replace the case's managed ticket (#3174): link an existing ticket by key, or open a new one.

    The old ticket stays in the case history; a new ticket replaces one only (the
    first ticket of a case stays the Mobilize decision's). 422 with ``{code, message}``
    when nothing changed, *code* one of ``ticketing.RELINK_REFUSALS`` (an unknown key,
    no ticket to replace, a closed case, no ticketing), so the page words it itself.
    """
    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    shown = await visible_case(db, case_id, str(user.id), vertical, for_update=True)
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    (case, rows, _), rendered = shown
    await require_acts_on(db, user, rows, vertical)
    pending = pending_events.PendingEvents()
    key = (body.key or "").strip()
    answer = await ticketing.sync_one(
        db,
        case,
        events=pending,
        relink_key=key,
        recreate=not key,
        # #6225: the case page's relink is an explicit replace: the old ticket is retired.
        replace=True,
        # A person's action on the case page: the daily cap binds an agent's ticket only (#2901).
        by_person=True,
        preconditions=await remediation_preconditions.remediation_preconditions(db, case.id) if not key else (),
        # #5645: a case with no loop severity is ticketed at the priority the page shows.
        shown_priority=str((rendered or {}).get("priority") or ""),
    )
    if not answer.get("connected"):
        message = str(answer.get("reason") or ticketing.NOT_CONNECTED)
        raise HTTPException(status_code=422, detail={"code": "not_connected", "message": message})
    if answer.get("action") not in ticketing.RELINK_DONE:
        message = "; ".join(answer.get("notes") or []) or "nothing changed"
        raise HTTPException(status_code=422, detail={"code": str(answer.get("code") or ""), "message": message})
    await db.commit()
    await case_publish.publish_pending(pending)
    refreshed = await visible_case(db, case_id, str(user.id), vertical)
    if refreshed is None:
        raise HTTPException(status_code=404, detail="Case not found")
    return refreshed[1]


@router.post("/{case_id}/ticket/open")
async def open_ctem_case_ticket(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """A person opens the case's ticket from the case page, at any open stage (#5149).

    The Community Edition path, and the person's own action in every edition: no Mobilize decision is
    needed and the daily cap does not bind it (#2901); the eligibility policy only notes the override
    (#4904). One ticket per case (or per named target, #5153): a second open answers the same ticket.
    422 with ``{code, message}`` when nothing was opened (not connected, a closed case, a creation
    error that stays pending for the scheduled retry).
    """
    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    shown = await visible_case(db, case_id, str(user.id), vertical, for_update=True)
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    (case, rows, _), rendered = shown
    await require_acts_on(db, user, rows, vertical)
    pending = pending_events.PendingEvents()
    answer = await ticketing.sync_one(
        db,
        case,
        create=True,
        events=pending,
        by_person=True,
        preconditions=await remediation_preconditions.remediation_preconditions(db, case.id),
        # #6637: the approved steps, none when the newest Mobilize answer refused or was written in words.
        steps=(await ticketing.mobilize_standing(db, case.id)).opening_plan(),
        # #5645: a case with no loop severity is ticketed at the priority the page shows.
        shown_priority=str((rendered or {}).get("priority") or ""),
    )
    if not answer.get("connected"):
        message = str(answer.get("reason") or ticketing.NOT_CONNECTED)
        raise HTTPException(status_code=422, detail={"code": "not_connected", "message": message})
    if not (answer.get("ticket") or answer.get("tickets")):
        message = "; ".join(answer.get("notes") or []) or str(answer.get("error") or "nothing was opened")
        await db.commit()
        raise HTTPException(status_code=422, detail={"code": "not_opened", "message": message})
    await db.commit()
    await case_publish.publish_pending(pending)
    refreshed = await visible_case(db, case_id, str(user.id), vertical)
    if refreshed is None:
        raise HTTPException(status_code=404, detail="Case not found")
    return refreshed[1]


@router.post("/{case_id}/ticket/detach")
async def detach_ctem_case_ticket(
    case_id: uuid.UUID,
    body: CaseTicketDetach | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Detach the case's managed ticket (#4935): no relink and no new ticket; the ticket stays in the history.

    The sync never pulls, pushes, re-tests or reopens it again, and the case gets an audit note.
    422 with ``{code, message}`` when nothing changed, *code* one of ``ticketing.DETACH_REFUSALS``.
    """
    _require_xtm_one()
    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    shown = await visible_case(db, case_id, str(user.id), vertical, for_update=True)
    if shown is None or demo_hidden_from(shown[0][0], user):
        raise HTTPException(status_code=404, detail="Case not found")
    (case, rows, _), _ = shown
    await require_acts_on(db, user, rows, vertical)
    pending = pending_events.PendingEvents()
    answer = await ticketing.sync_one(
        db,
        case,
        events=pending,
        detach=True,
        actor=str(user.id),
        detach_reason=(body.reason if body else None) or "",
    )
    if not answer.get("connected"):
        message = str(answer.get("reason") or ticketing.NOT_CONNECTED)
        raise HTTPException(status_code=422, detail={"code": "not_connected", "message": message})
    if answer.get("action") != "detached":
        message = "; ".join(answer.get("notes") or []) or "nothing changed"
        raise HTTPException(status_code=422, detail={"code": str(answer.get("code") or ""), "message": message})
    await db.commit()
    await case_publish.publish_pending(pending)
    refreshed = await visible_case(db, case_id, str(user.id), vertical)
    if refreshed is None:
        raise HTTPException(status_code=404, detail="Case not found")
    return refreshed[1]
