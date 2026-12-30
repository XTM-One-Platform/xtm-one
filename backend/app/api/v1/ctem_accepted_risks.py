# SPDX-License-Identifier: Apache-2.0

"""The accepted-risk ledger (#6744): list, read, add, correct and end accepted risks, with what a change will do.

Reading follows the CTEM read right, and an entry of a case the caller does not see is counted, never shown. An entry
of a case is changed by whoever may change that case; any other, and one that covers everywhere, by an administrator.
"""

from __future__ import annotations

import uuid
from contextlib import suppress
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1 import ctem_cases as cases_api
from app.core.database import get_db
from app.models.ctem_accepted_risk import REASON_PERSON, VIA_DIRECT, CtemAcceptedRisk
from app.models.user import User
from app.services.ctem.cases import acceptance_edit, acceptance_leave, case_publish
from app.services.ctem.cases import cases as rules
from app.services.ctem.core import access as ctem_access
from app.services.ctem.core import clock
from app.services.ctem.core.verticals import normalize_vertical
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.risks import accepted_risk_edit as edits
from app.services.ctem.risks import accepted_risk_view as views
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.scoping import acceptance_reach, pending_events

router = APIRouter(dependencies=[Depends(cases_api._require_ctem_right)])


class CoveredItem(BaseModel):
    """What is accepted, and where: *everywhere*, or the devices, assets or groups named."""

    model_config = ConfigDict(extra="forbid")

    #: CVE ids, products or findings, by name.
    what: list[str] = Field(min_length=1, max_length=500)
    everywhere: bool = False
    places: list[str] = Field(default_factory=list, max_length=2000)


class RemovedItem(BaseModel):
    """What it no longer covers: only *what* is everywhere, only *places* is every flaw there."""

    model_config = ConfigDict(extra="forbid")

    what: list[str] = Field(default_factory=list, max_length=500)
    places: list[str] = Field(default_factory=list, max_length=2000)


class RiskChange(BaseModel):
    """A field left out is kept."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=2000)
    owner_user_id: uuid.UUID | None = None
    owner_group_id: uuid.UUID | None = None
    expires_at: datetime | None = None
    #: The person says it has no end date; never with ``expires_at``.
    no_end_date: bool = False
    covers: list[CoveredItem] | None = Field(default=None, min_length=1, max_length=200)
    #: Instead of ``covers``: what to take out of it and what to add, the rest kept as it is.
    remove: RemovedItem | None = None
    add: list[CoveredItem] = Field(default_factory=list, max_length=200)
    end: bool = False


class RiskChangeRequest(RiskChange):
    #: Why the entry changes, kept in its history.
    why: str = Field(min_length=1, max_length=2000)
    #: The ``revision`` the entry was read at: another change since answers 409, nothing saved.
    revision: str | None = None


class NewRisk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=300)
    covers: list[CoveredItem] = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=2000)
    owner_user_id: uuid.UUID | None = None
    owner_group_id: uuid.UUID | None = None
    expires_at: datetime | None = None
    no_end_date: bool = False


class ImpactResponse(BaseModel):
    #: The signals the entry holds now, and those the change sends back to the scope gate.
    held: int
    judged_again: int
    #: Current signals the change covers from now on, and the open cases they are on. A case stays open; a signal
    #: leaves the case of an update that has other work left (#7356).
    reaches: int
    reaches_cases: int
    #: Not every signal held, or every current signal, was compared: the counts of each are minimums.
    more: bool
    reaches_more: bool
    #: The case that reopens as New.
    reopens_case_id: str | None
    #: It accepts more than before.
    widens: bool


class NewRiskImpact(BaseModel):
    """What a risk to add would cover."""

    model_config = ConfigDict(extra="forbid")

    covers: list[CoveredItem] = Field(min_length=1, max_length=200)


class BulkChange(BaseModel):
    """End several accepted risks, or give them one end date (*expires_at*, or *no_end_date*)."""

    model_config = ConfigDict(extra="forbid")

    ids: list[uuid.UUID] = Field(min_length=1, max_length=200)
    expires_at: datetime | None = None
    no_end_date: bool = False
    end: bool = False

    @model_validator(mode="after")
    def _one_change(self) -> BulkChange:
        if [self.end, self.expires_at is not None, self.no_end_date].count(True) != 1:
            raise ValueError("End the accepted risks, give them an end date, or say that they have none.")
        return self


class BulkChangeRequest(BulkChange):
    #: Why the entries change, kept in the history of each.
    why: str = Field(min_length=1, max_length=2000)


class BulkRefusal(BaseModel):
    id: str
    title: str
    reason: str


class BulkImpactResponse(BaseModel):
    #: How many of the entries can change, and why the others cannot.
    changes: int
    refused: list[BulkRefusal]
    held: int
    judged_again: int
    more: bool
    #: How many cases reopen as New at once: none on a change of date.
    reopens: int
    #: How many of their cases are still accepted: they reopen when the entries end.
    cases: int
    widens: bool


class BulkChangeResponse(BaseModel):
    changed: list[str]
    refused: list[BulkRefusal]


def _items(covers: list[CoveredItem] | None) -> tuple[ledger.Item, ...] | None:
    if covers is None:
        return None
    for item in covers:
        if item.everywhere == bool([p for p in item.places if p.strip()]):
            raise HTTPException(status_code=422, detail="Say where it applies: name the places, or everywhere.")
    return tuple(ledger.named_item(what, [] if i.everywhere else i.places) for i in covers for what in i.what)


def _changed_items(entry: CtemAcceptedRisk, body: RiskChange) -> tuple[ledger.Item, ...] | None:
    if body.covers is not None or not (body.remove or body.add):
        return _items(body.covers)
    held = tuple(ledger.item_of(raw) for raw in entry.covers or [])
    if body.remove and (body.remove.what or body.remove.places):
        try:
            held = edits.without(held, body.remove.what, body.remove.places)
        except edits.RiskChangeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    return (*held, *(_items(body.add) or ()))


def _change(entry: CtemAcceptedRisk, body: RiskChange) -> edits.Change:
    owned = body.owner_user_id is not None or body.owner_group_id is not None
    return edits.Change(
        reason=body.reason,
        owner=(body.owner_user_id, None if body.owner_user_id else body.owner_group_id, "") if owned else None,
        expires_at=clock.as_utc(body.expires_at),
        no_end_date=body.no_end_date,
        items=_changed_items(entry, body),
        end=body.end,
    )


async def _scope(db: AsyncSession, user: User) -> tuple[uuid.UUID, str]:
    cases_api._require_xtm_one()
    return await cases_api._organization_id(db), normalize_vertical(getattr(user, "ctem_vertical", None))


async def _found(db: AsyncSession, risk_id: uuid.UUID, user: User, *, lock: bool = False) -> CtemAcceptedRisk:
    """The entry, 404 when it is unknown here or of a case the caller does not see."""
    organization_id, vertical = await _scope(db, user)
    query = select(CtemAcceptedRisk).where(
        CtemAcceptedRisk.id == risk_id,
        CtemAcceptedRisk.organization_id == organization_id,
        CtemAcceptedRisk.vertical == vertical,
    )
    entry = (await db.execute(query.with_for_update() if lock else query)).scalar_one_or_none()
    if entry is not None and entry.case_id is not None:
        shown = await cases_api.visible_case(db, entry.case_id, str(user.id), vertical, for_update=lock)
        if shown is None:
            entry = None
    if entry is None:
        raise HTTPException(status_code=404, detail="Accepted risk not found")
    return entry


async def _answer(db: AsyncSession, entry: CtemAcceptedRisk, user: User) -> dict[str, Any]:
    view = await cases_api.list_view(db, str(user.id), entry.vertical) if entry.case_id else None
    facts = view
    if facts is None:
        # An entry of no case reads its flaws there too; it answers without them while the view builds.
        with suppress(view_of.ViewRebuildingError):
            facts = await view_of.viewer_view(db, str(user.id), entry.vertical, stale_ok=True)
    now, everyone = datetime.now(UTC), lambda _rows: True
    rows, _ = await views.read_rows(
        db, entry.organization_id, entry.vertical, now=now, sees=everyone, only=entry.id, view=facts
    )
    refused = await edits.refusal(db, user, entry)
    detail = views.detail_of(entry, rows[0], await views.names_in(db, entry))
    reported = await views.reported_items(db, entry, view)
    items = [
        {**item, "reported_open": known[0] if known else None, "reported_total": known[1] if known else None}
        for item, known in zip(detail["items"], reported, strict=True)
    ]
    return {
        **detail,
        "items": items,
        "sources_read_at": view.built_at.isoformat() if view is not None and view.built_at else None,
        "can_change": refused is None,
        "change_refusal": refused,
    }


@router.get("")
async def list_accepted_risks(
    status: Annotated[list[str] | None, Query()] = None,
    accepted_by: Annotated[list[str] | None, Query()] = None,
    owner: Annotated[list[str] | None, Query()] = None,
    origin: Annotated[list[str] | None, Query()] = None,
    via: Annotated[list[str] | None, Query()] = None,
    reason_source: Annotated[list[str] | None, Query()] = None,
    subject: Annotated[list[str] | None, Query()] = None,
    covers: Annotated[list[str] | None, Query()] = None,
    priority: Annotated[list[str] | None, Query()] = None,
    reported: Annotated[list[str] | None, Query()] = None,
    changed_by: Annotated[list[str] | None, Query()] = None,
    ends: Annotated[list[Literal["14", "30", "90", "later", "none"]] | None, Query()] = None,
    accepted: Annotated[list[Literal["7", "30", "90", "older", "unknown"]] | None, Query()] = None,
    product: Annotated[list[str] | None, Query()] = None,
    primary_asset: Annotated[list[Literal["yes", "no", "unknown"]] | None, Query()] = None,
    known_exploited: Annotated[list[Literal["yes", "no", "unknown"]] | None, Query()] = None,
    held: Annotated[list[Literal["yes", "no"]] | None, Query()] = None,
    scope: Literal["active", "ending_soon", "ended", "all"] = "all",
    group: Literal["accepted_by", "origin", "product", "month"] | None = None,
    case_id: uuid.UUID | None = None,
    search: Annotated[str, Query(max_length=300)] = "",
    sort: Literal[
        "expires_at", "accepted_at", "title", "status", "signals_held", "cvss", "epss", "updated_at", "priority"
    ] = "expires_at",
    order: Literal["asc", "desc"] = "asc",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 25,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The accepted risks: the page, the counts of each scope, the choices of each filter, and how many are hidden.

    ``known_exploited`` and ``held`` take ``yes`` or ``no``, as every filter takes its values; ``known_exploited`` is
    ``unknown`` when the facts of a flaw were not read.
    """
    organization_id, vertical = await _scope(db, user)
    now = datetime.now(UTC)
    view = await cases_api.list_view(db, str(user.id), vertical)
    rows, hidden = await views.read_rows(
        db, organization_id, vertical, now=now, sees=lambda rows: bool(view_of.visible_members(rows, view)), view=view
    )
    wanted = {
        "status": status,
        "accepted_by": accepted_by,
        "owner": owner,
        "origin": origin,
        "via": via,
        "reason_source": reason_source,
        "subject": subject,
        "covers": covers,
        "priority": priority,
        "reported": reported,
        "changed_by": changed_by,
        "ends": ends,
        "known_exploited": known_exploited,
        "held": held,
        "accepted": accepted,
        "product": product,
        "primary_asset": primary_asset,
        "scope": scope,
        "case_id": case_id,
        "search": search,
    }
    answer = views.page(rows, wanted, sort=sort, order=order, offset=offset, limit=limit, now=now, group=group)
    right = await ctem_access.level(db, user)
    # As ``edits.refusal`` decides, from what the row says.
    items = [
        {
            **row,
            "can_change": right == "admin"
            or (right == "decide" and row["case"] is not None and row["covers_kind"] != ledger.EVERYWHERE),
        }
        for row in answer["items"]
    ]
    return {
        **answer,
        "items": items,
        "hidden": hidden,
        "can_add": right == "admin",
        "sources_read_at": view.built_at.isoformat() if view.built_at else None,
    }


@router.post("/impact", response_model=ImpactResponse)
async def read_impact_of_new(
    body: NewRiskImpact, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> ImpactResponse:
    """What a risk to add would reach now; nothing is written."""
    organization_id, vertical = await _scope(db, user)
    items = _items(body.covers) or ()
    return _impact(await acceptance_reach.impact_of_new(db, organization_id, vertical, items, now=datetime.now(UTC)))


async def _refused(db: AsyncSession, user: User, entry: CtemAcceptedRisk, change: edits.Change) -> str | None:
    if (refused := await edits.refusal(db, user, entry)) is not None:
        return refused
    try:
        edits.check(entry, change, revision=None, now=datetime.now(UTC))
    except edits.RiskChangeError as exc:
        return str(exc)
    return None


def _bulk_change(body: BulkChange) -> edits.Change:
    return edits.Change(expires_at=clock.as_utc(body.expires_at), no_end_date=body.no_end_date, end=body.end)


@router.post("/bulk/impact", response_model=BulkImpactResponse)
async def read_bulk_impact(
    body: BulkChange, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> BulkImpactResponse:
    """What one change does to several accepted risks, summed; nothing is written."""
    change, kept, refused = _bulk_change(body), [], []
    for risk_id in dict.fromkeys(body.ids):
        try:
            entry = await _found(db, risk_id, user)
        except HTTPException as exc:
            refused.append(BulkRefusal(id=str(risk_id), title="", reason=str(exc.detail)))
            continue
        if (reason := await _refused(db, user, entry, change)) is not None:
            refused.append(BulkRefusal(id=str(risk_id), title=entry.title, reason=reason))
        else:
            kept.append(entry)
    read, cases = await acceptance_reach.impact_together(db, kept, change, now=datetime.now(UTC))
    return BulkImpactResponse(
        changes=len(kept),
        refused=refused,
        held=read.held,
        judged_again=read.judged_again,
        more=read.more,
        reopens=cases if change.end else 0,
        cases=cases,
        widens=read.widens,
    )


@router.post("/bulk", response_model=BulkChangeResponse)
async def change_accepted_risks(
    body: BulkChangeRequest, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> BulkChangeResponse:
    """One change on several accepted risks, each saved on its own: one refused leaves the others changed."""
    changed: list[str] = []
    refused: list[BulkRefusal] = []
    for risk_id in dict.fromkeys(body.ids):
        title = ""
        try:
            entry = await _found(db, risk_id, user, lock=True)
            title = entry.title
            await _change_entry(db, user, entry, _bulk_change(body), why=body.why, revision=None)
            changed.append(str(risk_id))
        except HTTPException as exc:
            await db.rollback()
            await db.refresh(user)  # A rollback expires it, and the next entry reads it.
            refused.append(BulkRefusal(id=str(risk_id), title=title, reason=str(exc.detail)))
    return BulkChangeResponse(changed=changed, refused=refused)


@router.get("/{risk_id}")
async def get_accepted_risk(
    risk_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict[str, Any]:
    """One accepted risk whole: what it covers, its history, and whether the caller may change it."""
    return await _answer(db, await _found(db, risk_id, user), user)


@router.get("/{risk_id}/signals")
async def list_held_signals(
    risk_id: uuid.UUID,
    search: Annotated[str, Query(max_length=300)] = "",
    sort: Literal["subject_ref", "subject_kind", "last_seen_at"] = "last_seen_at",
    order: Literal["asc", "desc"] = "desc",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 10,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """The signals the accepted risk holds now, by page; none once it has ended."""
    entry = await _found(db, risk_id, user)
    if ledger.status_of(entry, datetime.now(UTC)) != "active":
        return {"items": [], "total": 0}
    items, total = await views.held_page(db, entry, limit=limit, offset=offset, search=search, sort=sort, order=order)
    return {"items": items, "total": total}


@router.post("/{risk_id}/impact", response_model=ImpactResponse)
async def read_impact(
    risk_id: uuid.UUID, body: RiskChange, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> ImpactResponse:
    """What a change will do; nothing is written."""
    entry = await _found(db, risk_id, user)
    change = _change(entry, body)
    try:
        edits.check(entry, change, revision=None, now=datetime.now(UTC))
    except edits.RiskChangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return _impact(await acceptance_reach.impact(db, entry, change, now=datetime.now(UTC)))


def _impact(read: edits.Impact) -> ImpactResponse:
    return ImpactResponse(
        held=read.held,
        judged_again=read.judged_again,
        reaches=read.reaches,
        reaches_cases=read.reaches_cases,
        more=read.more,
        reaches_more=read.reaches_more,
        reopens_case_id=str(read.reopens) if read.reopens else None,
        widens=read.widens,
    )


async def _change_entry(
    db: AsyncSession, user: User, entry: CtemAcceptedRisk, change: edits.Change, *, why: str, revision: str | None
) -> edits.Impact:
    """Make *change* on the locked *entry* and commit it; what it did."""
    now = datetime.now(UTC)
    if (refused := await edits.refusal(db, user, entry, change.items)) is not None:
        raise HTTPException(status_code=403, detail=refused)
    pending = pending_events.PendingEvents()
    try:
        edits.check(entry, change, revision=revision, now=now)
        read = await acceptance_reach.impact(db, entry, change, now=now)
        await acceptance_edit.apply(
            db,
            entry,
            change,
            actor=str(user.id),
            actor_kind="user",
            accepted=ledger.Acceptance(by=user.id, at=now, reason_source=REASON_PERSON),
            why=why.strip(),
            now=now,
            events=pending,
        )
    except edits.StaleRiskError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (edits.RiskChangeError, rules.CaseRuleError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await edits.audit(db, user, "end" if change.end else "update", entry, why)
    await db.commit()
    await case_publish.publish_pending(pending)
    return read


@router.patch("/{risk_id}")
async def change_accepted_risk(
    risk_id: uuid.UUID,
    body: RiskChangeRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Correct or end an accepted risk: 422 when it is refused, 409 when it changed since it was read."""
    entry = await _found(db, risk_id, user, lock=True)
    read = await _change_entry(db, user, entry, _change(entry, body), why=body.why, revision=body.revision)
    await db.refresh(entry)
    return {**await _answer(db, entry, user), "impact": _impact(read).model_dump()}


@router.post("", status_code=201)
async def add_accepted_risk(
    body: NewRisk, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict[str, Any]:
    """Accept a risk that comes from no case (administrators)."""
    organization_id, vertical = await _scope(db, user)
    if (refused := await edits.refusal(db, user, None)) is not None:
        raise HTTPException(status_code=403, detail=refused)
    now, until = datetime.now(UTC), clock.as_utc(body.expires_at)
    if (until is None) is not body.no_end_date:
        raise HTTPException(status_code=422, detail="Give an end date, or say that it has none.")
    if until is not None and until <= now:
        raise HTTPException(status_code=422, detail="The end date must be in the future.")
    if body.owner_user_id is None and body.owner_group_id is None:
        raise HTTPException(status_code=422, detail="An accepted risk needs an owner: a person or a team.")
    entry = ledger.add_direct(
        db,
        organization_id=organization_id,
        vertical=vertical,
        title=body.title.strip(),
        items=_items(body.covers) or (),
        facts=None,
        owner=(body.owner_user_id, None if body.owner_user_id else body.owner_group_id, ""),
        reason=body.reason.strip(),
        expires_at=until,
        accepted=ledger.Acceptance(by=user.id, at=now, via=VIA_DIRECT, reason_source=REASON_PERSON),
        actor=str(user.id),
        at=now,
    )
    pending = pending_events.PendingEvents()
    await acceptance_leave.leave_open_cases(db, entry, now=now, events=pending)
    await edits.audit(db, user, "create", entry, body.reason)
    await db.commit()
    await case_publish.publish_pending(pending)
    return await _answer(db, entry, user)
