# SPDX-License-Identifier: Apache-2.0

"""The ticket behaviours of the CTEM cases (#5258): ``/api/v1/cases/ticket-behaviors``.

One Default per organization (seeded empty, never deleted) and one behaviour per team
(``services/ctem/ticketing/ticket_behaviors.py``). Any signed-in user reads; administrators write.

- ``GET ""``: every behaviour, the Default first, with its team's name;
- ``POST ""``: a team behaviour (422 no team or no target, 409 ``team_taken``);
- ``PUT /{id}``: replace one behaviour's fields (409 ``stale`` with a ``revision`` another save replaced);
- ``DELETE /{id}``: a team behaviour (409 ``default_undeletable`` on the Default);
- ``POST /sync-options``: the Jira fields and assignable users the dialog offers for the behaviour it edits.

Every write checks the target with its credential (``ctem_ticketing.target_problem``),
rebinds the fleets' Ticketing capability and writes one audit entry.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.core.database import get_db
from app.models.user import User
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.organizations import get_primary as get_primary_organization

router = APIRouter()


class TicketBehaviorOut(BaseModel):
    id: str
    #: ``default`` for the Default; the ticket correlation suffix of a team behaviour.
    key: str
    is_default: bool
    name: str
    owner_group_id: str | None
    owner_group_name: str | None
    integration: str
    project: str
    repository_mode: str
    repository: str
    #: The ticket behaviour and eligibility (``TicketingSync`` fields).
    sync: dict[str, Any]
    #: Whether this behaviour opens tickets (an integration is set).
    configured: bool
    revision: int
    updated_at: str | None
    #: The display name of ``sync.assignee`` read through the integration (#5394); ``None``: no assignee or
    #: not resolved (user removed, integration down), so the screen never shows the raw account id.
    assignee_name: str | None = None


class TicketBehaviorList(BaseModel):
    behaviors: list[TicketBehaviorOut]


class SaveTicketBehavior(tb.TicketBehaviorFields):
    #: The revision the dialog was opened on (PUT): another save since answers 409, nothing saved.
    revision: int | None = None


class TicketingSyncOptions(BaseModel):
    #: The behaviour's provider (jira, servicenow, github), ``None`` when no adapter (``reason`` says why).
    provider: str | None = None
    reason: str | None = None
    #: The cause the dialog names and acts on: not_connected, not_authorized, no_site, integration_missing,
    #: unavailable, unread.
    reason_code: str | None = None
    #: Jira: the create-screen custom fields ``{id: {name, values}}`` (values ``None``: free field); ``None``: not read.
    fields: dict[str, Any] | None = None
    #: Jira: the assignable users matching ``q``, ``[{account_id, name}]``; ``None``: not read.
    users: list[dict[str, str]] | None = None
    #: Jira: the display name of the given assignee, ``None`` when not found.
    assignee_name: str | None = None


def _refuse(exc: tb.BehaviorError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.detail())


async def _organization_id(db: AsyncSession) -> uuid.UUID:
    primary = await get_primary_organization(db)
    if primary is None:
        raise HTTPException(status_code=409, detail={"code": "no_organization", "message": "No organization yet."})
    return primary.id


async def _answer(db: AsyncSession, organization_id: uuid.UUID) -> TicketBehaviorList:
    from app.models.group import Group
    from app.services.ctem.ticketing.ticketing import assignee_names

    await tb.ensure_default(db, organization_id)
    rows = await tb.rows(db, organization_id)
    group_ids = [r.owner_group_id for r in rows if r.owner_group_id is not None]
    names: dict[Any, str] = {}
    if group_ids:
        rows_ = (await db.execute(select(Group.id, Group.name).where(Group.id.in_(group_ids)))).all()
        names = {group_id: str(name) for group_id, name in rows_}
    ordered = sorted(
        rows,
        key=lambda r: (not r.is_default, (names.get(r.owner_group_id) or r.name or "").casefold(), str(r.id)),
    )
    # The Jira lookups run concurrently (one timeout at most); the writes commit before this read (#5394).
    assignees = await assignee_names(db, [tb.fields_of(r) for r in ordered])
    return TicketBehaviorList(
        behaviors=[
            TicketBehaviorOut(
                **tb.serialize(r, group_name=names.get(r.owner_group_id, "") if r.owner_group_id else ""),
                assignee_name=name,
            )
            for r, name in zip(ordered, assignees, strict=True)
        ]
    )


async def _after_write(db: AsyncSession, admin: User, organization_id: uuid.UUID, action: str, summary: str) -> None:
    from app.services.audit import log_audit
    from app.services.ctem.ticketing.ticketing_targets import rebind_ticketing_capability

    await rebind_ticketing_capability(db, tb.of_rows(await tb.rows(db, organization_id)))
    await log_audit(
        db,
        user=admin,
        action=action,
        entity_type="ctem_ticket_behavior",
        entity_name="Ticket behavior",
        summary=summary,
        details={},
    )


async def _checked(db: AsyncSession, fields: tb.TicketBehaviorFields) -> None:
    from app.services.ctem.ticketing.ticketing import target_problem

    problem = await target_problem(db, fields)
    if problem:
        raise HTTPException(status_code=422, detail=problem)


@router.get("", response_model=TicketBehaviorList)
async def list_ticket_behaviors(
    db: AsyncSession = Depends(get_db), _user: User = Depends(get_current_user)
) -> TicketBehaviorList:
    """Every ticket behaviour, the Default first (seeded empty when missing), then the teams' by name."""
    organization_id = await _organization_id(db)
    answer = await _answer(db, organization_id)
    await db.commit()
    return answer


@router.post("", response_model=TicketBehaviorList, status_code=201)
async def create_ticket_behavior(
    body: SaveTicketBehavior, db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)
) -> TicketBehaviorList:
    """Add one team's ticket behaviour (administrators): 422 no team or no target, 409 the team has one."""
    organization_id = await _organization_id(db)
    fields = tb.TicketBehaviorFields(**body.model_dump(exclude={"revision"}))
    await _checked(db, fields)
    try:
        row = await tb.create(db, organization_id, fields, author_user_id=admin.id)
    except tb.BehaviorError as exc:
        await db.rollback()
        raise _refuse(exc) from None
    await _after_write(db, admin, organization_id, "create", f"Ticket behavior added: {row.name or row.slug}")
    # Commit the write first: the answer reads the assignee names through the integration (#5394).
    await db.commit()
    answer = await _answer(db, organization_id)
    await db.commit()
    return answer


@router.put("/{behavior_id}", response_model=TicketBehaviorList)
async def update_ticket_behavior(
    behavior_id: uuid.UUID,
    body: SaveTicketBehavior,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> TicketBehaviorList:
    """Replace one ticket behaviour's fields (administrators): the Default keeps no team, a team stays unique."""
    organization_id = await _organization_id(db)
    fields = tb.TicketBehaviorFields(**body.model_dump(exclude={"revision"}))
    await _checked(db, fields)
    try:
        row = await tb.update(
            db, organization_id, behavior_id, fields, author_user_id=admin.id, expected_revision=body.revision
        )
    except tb.BehaviorError as exc:
        await db.rollback()
        raise _refuse(exc) from None
    label = "Default" if row.is_default else (row.name or row.slug)
    await _after_write(db, admin, organization_id, "update", f"Ticket behavior saved: {label}")
    # Commit the write first: the answer reads the assignee names through the integration (#5394).
    await db.commit()
    answer = await _answer(db, organization_id)
    await db.commit()
    return answer


@router.delete("/{behavior_id}", response_model=TicketBehaviorList)
async def delete_ticket_behavior(
    behavior_id: uuid.UUID, db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)
) -> TicketBehaviorList:
    """Delete one team's ticket behaviour (administrators); the Default answers 409 ``default_undeletable``."""
    organization_id = await _organization_id(db)
    try:
        row = await tb.get(db, organization_id, behavior_id)
        label = row.name or row.slug
        await tb.delete(db, organization_id, behavior_id)
    except tb.BehaviorError as exc:
        await db.rollback()
        raise _refuse(exc) from None
    await _after_write(db, admin, organization_id, "delete", f"Ticket behavior deleted: {label}")
    # Commit the write first: the answer reads the assignee names through the integration (#5394).
    await db.commit()
    answer = await _answer(db, organization_id)
    await db.commit()
    return answer


@router.post("/sync-options", response_model=TicketingSyncOptions)
async def ticket_behavior_sync_options(
    body: tb.TicketBehaviorFields,
    q: str = Query(default="", max_length=100),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> TicketingSyncOptions:
    """The Jira fields and assignable users the dialog offers for the behaviour it edits, before it is saved."""
    from app.services.ctem.ticketing.ticketing import sync_field_options

    return TicketingSyncOptions(**await sync_field_options(db, body, q))
