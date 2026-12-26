# SPDX-License-Identifier: Apache-2.0

"""The accepted-risk ledger (#6744): list, read, add, correct and end accepted risks, with what a change will do.

Reading follows the CTEM read right, and an entry of a case the caller does not see is counted, never shown. An entry
of a case is changed by whoever may change that case; any other, and one that covers everywhere, by an administrator.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1 import ctem_cases as cases_api
from app.core.database import get_db
from app.models.ctem_accepted_risk import REASON_PERSON, VIA_DIRECT, CtemAcceptedRisk
from app.models.user import User
from app.services import ctem_accepted_risk_edit as edits
from app.services import ctem_accepted_risk_view as views
from app.services import ctem_accepted_risks as ledger
from app.services import ctem_access, ctem_case_loop
from app.services import ctem_cases as rules
from app.services import ctem_cases_view as view_of
from app.services.audit import log_audit
from app.services.ctem_verticals import normalize_vertical

router = APIRouter(dependencies=[Depends(cases_api._require_ctem_right)])

ADMIN_ONLY = "Only an administrator changes an accepted risk that comes from no case or covers everywhere."


class CoveredItem(BaseModel):
    """What is accepted, and where: *everywhere*, or the devices, assets or groups named."""

    model_config = ConfigDict(extra="forbid")

    #: CVE ids, products or findings, by name.
    what: list[str] = Field(min_length=1, max_length=500)
    everywhere: bool = False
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
    #: Current signals the change covers from now on; they stay where they are.
    reaches: int
    #: There are more signals than were compared: the counts are minimums.
    more: bool
    #: The case that reopens as New.
    reopens_case_id: str | None
    #: It accepts more than before.
    widens: bool


def _items(covers: list[CoveredItem] | None) -> tuple[ledger.Item, ...] | None:
    if covers is None:
        return None
    for item in covers:
        if item.everywhere == bool([p for p in item.places if p.strip()]):
            raise HTTPException(status_code=422, detail="Say where it applies: name the places, or everywhere.")
    return tuple(ledger.named_item(what, [] if i.everywhere else i.places) for i in covers for what in i.what)


def _change(body: RiskChange) -> edits.Change:
    owned = body.owner_user_id is not None or body.owner_group_id is not None
    return edits.Change(
        reason=body.reason,
        owner=(body.owner_user_id, None if body.owner_user_id else body.owner_group_id, "") if owned else None,
        expires_at=rules.as_utc(body.expires_at),
        no_end_date=body.no_end_date,
        items=_items(body.covers),
        end=body.end,
    )


async def _seen(db: AsyncSession, user: User, vertical: str) -> Any:
    view = await cases_api.list_view(db, str(user.id), vertical)
    return lambda rows: bool(view_of.visible_members(rows, view))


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


async def refusal(db: AsyncSession, user: User, entry: CtemAcceptedRisk, items: Any = None) -> str | None:
    """Why *user* may not change *entry*, to cover *items* when given; ``None`` when they may."""
    if await ctem_access.level(db, user) == "admin":
        return None
    covers = items if items is not None else [ledger.item_of(raw) for raw in entry.covers or []]
    if entry.case_id is None or any(item.where == ledger.EVERYWHERE for item in covers):
        return ADMIN_ONLY
    return await ctem_access.refusal(db, user, write=True)


async def _answer(db: AsyncSession, entry: CtemAcceptedRisk, user: User) -> dict[str, Any]:
    rows, _ = await views.read_rows(
        db, entry.organization_id, entry.vertical, now=datetime.now(UTC), sees=lambda _rows: True, only=entry.id
    )
    refused = await refusal(db, user, entry)
    detail = views.detail_of(entry, rows[0], await views.names_in(db, entry))
    return {**detail, "can_change": refused is None, "change_refusal": refused}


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
    known_exploited: bool | None = None,
    soon: bool | None = None,
    held: bool | None = None,
    mine: bool = False,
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
    """The accepted risks: the page, the counts of each scope, the choices of each filter, and how many are hidden."""
    organization_id, vertical = await _scope(db, user)
    now = datetime.now(UTC)
    rows, hidden = await views.read_rows(db, organization_id, vertical, now=now, sees=await _seen(db, user, vertical))
    wanted = {
        "status": status,
        "accepted_by": [str(user.id)] if mine else accepted_by,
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
        "soon": soon,
        "held": held,
        "case_id": case_id,
        "search": search,
    }
    answer = views.page(rows, wanted, sort=sort, order=order, offset=offset, limit=limit, now=now)
    return {**answer, "hidden": hidden, "can_add": await ctem_access.level(db, user) == "admin"}


@router.get("/{risk_id}")
async def get_accepted_risk(
    risk_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict[str, Any]:
    """One accepted risk whole: what it covers, its history, and whether the caller may change it."""
    return await _answer(db, await _found(db, risk_id, user), user)


@router.post("/{risk_id}/impact", response_model=ImpactResponse)
async def read_impact(
    risk_id: uuid.UUID, body: RiskChange, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> ImpactResponse:
    """What a change will do; nothing is written."""
    entry = await _found(db, risk_id, user)
    change = _change(body)
    try:
        edits.check(entry, change, revision=None, now=datetime.now(UTC))
    except edits.RiskChangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return _impact(await edits.impact(db, entry, change, now=datetime.now(UTC)))


def _impact(read: edits.Impact) -> ImpactResponse:
    return ImpactResponse(
        held=read.held,
        judged_again=read.judged_again,
        reaches=read.reaches,
        more=read.more,
        reopens_case_id=str(read.reopens) if read.reopens else None,
        widens=read.widens,
    )


@router.patch("/{risk_id}")
async def change_accepted_risk(
    risk_id: uuid.UUID,
    body: RiskChangeRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Correct or end an accepted risk: 422 when it is refused, 409 when it changed since it was read."""
    entry = await _found(db, risk_id, user, lock=True)
    change, now = _change(body), datetime.now(UTC)
    if (refused := await refusal(db, user, entry, change.items)) is not None:
        raise HTTPException(status_code=403, detail=refused)
    pending = ctem_case_loop.PendingEvents()
    try:
        edits.check(entry, change, revision=body.revision, now=now)
        read = await edits.impact(db, entry, change, now=now)
        await edits.apply(
            db,
            entry,
            change,
            actor=str(user.id),
            actor_kind="user",
            accepted=ledger.Acceptance(by=user.id, at=now, reason_source=REASON_PERSON),
            why=body.why.strip(),
            now=now,
            events=pending,
        )
    except edits.StaleRiskError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (edits.RiskChangeError, rules.CaseRuleError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await _audit(db, user, "end" if change.end else "update", entry, body.why)
    await db.commit()
    await ctem_case_loop.publish_pending(pending)
    await db.refresh(entry)
    return {**await _answer(db, entry, user), "impact": _impact(read).model_dump()}


@router.post("", status_code=201)
async def add_accepted_risk(
    body: NewRisk, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict[str, Any]:
    """Accept a risk that comes from no case (administrators)."""
    organization_id, vertical = await _scope(db, user)
    if await ctem_access.level(db, user) != "admin":
        raise HTTPException(status_code=403, detail=ADMIN_ONLY)
    now, until = datetime.now(UTC), rules.as_utc(body.expires_at)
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
    await db.flush()
    await _audit(db, user, "create", entry, body.reason)
    await db.commit()
    return await _answer(db, entry, user)


async def _audit(db: AsyncSession, user: User, action: str, entry: CtemAcceptedRisk, why: str) -> None:
    await log_audit(
        db,
        user=user,
        action=action,
        entity_type="ctem_accepted_risk",
        entity_id=entry.id,
        entity_name=entry.title[:255],
        summary=f"Accepted risk {entry.title!r}: {action}"[:500],
        details={"why": why, "case_id": str(entry.case_id) if entry.case_id else None},
    )
