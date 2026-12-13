# SPDX-License-Identifier: Apache-2.0

"""The ticket behaviours of the CTEM cases: one Default, then one per team (#5258).

``dev-docs/ctem-ticketing.md`` section 1bis. A behaviour (``models/ticket_behaviors.py``)
is where a case's ticket is opened (integration, project or repository) and how it
behaves (``TicketingSync``: the ticket behaviour and the ticket eligibility). A case's
assets route to the behaviour of their owning team, else to the Default: one ticket per
(case, behaviour). The Default is seeded at install, empty (no ticket) until an
integration is set, and is never deleted.

:func:`load` reads an organization's behaviours into :class:`TicketBehaviors`, the
value routing and the sync read; :func:`create`, :func:`update` and :func:`delete`
are the writes of the API and the agent tools, each refusing what the contract
forbids with :class:`BehaviorError` (its ``status`` is the HTTP answer).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.group import Group
from app.models.ticket_behaviors import TicketBehavior
from app.services.organization.profile import TicketingSync

#: The id the Default answers to in routing, ticket records and the API.
DEFAULT_ID = "default"
#: The name the Default is shown with.
DEFAULT_NAME = "Default"
#: Where a GitHub behaviour files its issue: one fixed repository, or the repository the finding is on.
REPOSITORY_MODES: tuple[str, ...] = ("fixed", "finding")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")


class BehaviorError(Exception):
    """A write the contract refuses: ``status`` 404, 409 or 422, ``code`` stable for the screen and the agents."""

    def __init__(self, status: int, code: str, message: str, field: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.field = field

    def detail(self) -> dict[str, str]:
        out = {"code": self.code, "message": self.message}
        if self.field:
            out["field"] = self.field
        return out


class TicketBehaviorFields(BaseModel):
    """The editable fields of one behaviour (the dialog's form, the agent tools' arguments)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=120)
    #: The owning team (a platform group id); ``None`` on the Default, required on every other behaviour.
    owner_group_id: uuid.UUID | None = None
    integration: str = Field(default="", max_length=100)
    project: str = Field(default="", max_length=200)
    repository_mode: str = Field(default="fixed", pattern="^(fixed|finding)$")
    repository: str = Field(default="", max_length=200)
    sync: TicketingSync = Field(default_factory=TicketingSync)


@dataclass(frozen=True)
class Behavior:
    """One behaviour as routing and the sync read it.

    ``id`` is :data:`DEFAULT_ID` for the Default and the row's slug otherwise: it suffixes the
    ticket correlation (``xtm-ctem-<case16>-<id>``) and names the ticket's target on the case.
    """

    id: str
    row_id: uuid.UUID | None
    name: str
    is_default: bool
    owner_group: str = ""
    integration: str = ""
    project: str = ""
    repository_mode: str = "fixed"
    repository: str = ""
    sync: TicketingSync = field(default_factory=TicketingSync)

    @property
    def configured(self) -> bool:
        """Whether this behaviour opens tickets: an integration is set (an empty Default opens none)."""
        return bool(self.integration.strip())


@dataclass(frozen=True)
class TicketBehaviors:
    """An organization's behaviours: the Default and the team behaviours, as routing reads them."""

    default_behavior: Behavior | None = None
    teams: tuple[Behavior, ...] = ()

    def all(self) -> list[Behavior]:
        """The Default first, then the team behaviours by name."""
        return ([self.default_behavior] if self.default_behavior is not None else []) + list(self.teams)

    def configured(self) -> list[Behavior]:
        return [b for b in self.all() if b.configured]

    def by_id(self, behavior_id: str) -> Behavior | None:
        return next((b for b in self.all() if b.id == behavior_id), None)

    def for_team(self, group_id: str) -> Behavior | None:
        return next((b for b in self.teams if group_id and b.owner_group == group_id), None)

    def default(self) -> Behavior | None:
        """The Default when it opens tickets, else ``None`` (an empty Default: no ticket)."""
        d = self.default_behavior
        return d if d is not None and d.configured else None

    def by_integration(self, integration_id: str) -> Behavior | None:
        """The first configured behaviour on *integration_id* (an inbound status event's integration)."""
        return next((b for b in self.configured() if b.integration.strip() == str(integration_id)), None)

    @property
    def any_configured(self) -> bool:
        return bool(self.configured())


def _behavior(row: TicketBehavior) -> Behavior:
    try:
        sync = TicketingSync.model_validate(row.sync or {})
    except ValidationError:
        sync = TicketingSync()
    return Behavior(
        id=DEFAULT_ID if row.is_default else (row.slug or str(row.id)),
        row_id=row.id,
        name=DEFAULT_NAME if row.is_default else (row.name or ""),
        is_default=bool(row.is_default),
        owner_group=str(row.owner_group_id) if row.owner_group_id is not None else "",
        integration=row.integration or "",
        project=row.project or "",
        repository_mode=row.repository_mode or "fixed",
        repository=row.repository or "",
        sync=sync,
    )


def of_rows(rows: list[TicketBehavior]) -> TicketBehaviors:
    """The :class:`TicketBehaviors` of *rows* (one organization's), team behaviours by name."""
    default = next((_behavior(r) for r in rows if r.is_default), None)
    teams = tuple(sorted((_behavior(r) for r in rows if not r.is_default), key=lambda b: (b.name.casefold(), b.id)))
    return TicketBehaviors(default_behavior=default, teams=teams)


async def rows(db: AsyncSession, organization_id: uuid.UUID) -> list[TicketBehavior]:
    return list(
        (await db.execute(select(TicketBehavior).where(TicketBehavior.organization_id == organization_id)))
        .scalars()
        .all()
    )


async def load(db: Any, organization_id: object) -> TicketBehaviors:
    """*organization_id*'s behaviours; empty (no ticket) when none is stored or the store cannot answer."""
    if not isinstance(organization_id, uuid.UUID) or not isinstance(db, AsyncSession):
        return TicketBehaviors()
    async with db.begin_nested():
        return of_rows(await rows(db, organization_id))


async def ensure_default(db: AsyncSession, organization_id: uuid.UUID) -> TicketBehavior:
    """The Default row of *organization_id*, seeded empty when missing (the caller commits)."""
    row = (
        await db.execute(
            select(TicketBehavior).where(
                TicketBehavior.organization_id == organization_id, TicketBehavior.is_default.is_(True)
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = TicketBehavior(organization_id=organization_id, is_default=True, slug="", sync={})
        db.add(row)
        await db.flush()
    return row


def _validate(fields: TicketBehaviorFields, *, is_default: bool) -> None:
    """Refuse a behaviour that cannot open a ticket (422), except an empty Default, which means no ticket."""
    integration = fields.integration.strip()
    where = fields.project.strip() or fields.repository.strip() or fields.repository_mode == "finding"
    if is_default and not integration and not where:
        return
    if not integration:
        raise BehaviorError(422, "integration_required", "Choose the ticketing integration.", "integration")
    if not where:
        raise BehaviorError(422, "project_required", "Choose the project the tickets are opened in.", "project")


async def _require_team(db: AsyncSession, group_id: uuid.UUID) -> None:
    """Refuse an owning team that is not a platform group (422 ``unknown_team``), before the flush.

    The foreign key would refuse it at the flush, where the error reads as a taken team.
    """
    if await db.get(Group, group_id) is None:
        raise BehaviorError(422, "unknown_team", "This team does not exist: choose another one.", "owner_group_id")


def _slug_for(name: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:40] or "team"
    if not _SLUG.fullmatch(base):
        base = "team"
    slug, n = base, 2
    while slug in taken or slug == DEFAULT_ID:
        slug, n = f"{base}-{n}", n + 1
    return slug


async def create(
    db: AsyncSession, organization_id: uuid.UUID, fields: TicketBehaviorFields, *, author_user_id: uuid.UUID | None
) -> TicketBehavior:
    """A new team behaviour (the caller commits): 422 without a team or a target, 409 when the team has one."""
    if fields.owner_group_id is None:
        raise BehaviorError(422, "team_required", "Choose the team this behavior applies to.", "owner_group_id")
    _validate(fields, is_default=False)
    await _require_team(db, fields.owner_group_id)
    existing = await rows(db, organization_id)
    if any(r.owner_group_id == fields.owner_group_id for r in existing):
        raise BehaviorError(409, "team_taken", "This team already has a ticket behavior: edit it.", "owner_group_id")
    row = TicketBehavior(
        organization_id=organization_id,
        is_default=False,
        owner_group_id=fields.owner_group_id,
        slug=_slug_for(fields.name or str(fields.owner_group_id)[:8], {r.slug for r in existing}),
        name=fields.name.strip(),
        integration=fields.integration.strip(),
        project=fields.project.strip(),
        repository_mode=fields.repository_mode,
        repository=fields.repository.strip(),
        sync=fields.sync.model_dump(mode="json"),
        author_user_id=author_user_id,
    )
    db.add(row)
    try:
        async with db.begin_nested():
            await db.flush()
    except IntegrityError as exc:
        raise BehaviorError(409, "team_taken", "This team already has a ticket behavior: edit it.") from exc
    return row


async def get(db: AsyncSession, organization_id: uuid.UUID, behavior_id: uuid.UUID) -> TicketBehavior:
    row = (
        await db.execute(
            select(TicketBehavior).where(
                TicketBehavior.organization_id == organization_id, TicketBehavior.id == behavior_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise BehaviorError(404, "not_found", "No such ticket behavior.")
    return row


async def update(
    db: AsyncSession,
    organization_id: uuid.UUID,
    behavior_id: uuid.UUID,
    fields: TicketBehaviorFields,
    *,
    author_user_id: uuid.UUID | None,
    expected_revision: int | None = None,
) -> TicketBehavior:
    """Replace one behaviour's fields (the caller commits). The Default keeps no team; a team stays unique."""
    row = await get(db, organization_id, behavior_id)
    if expected_revision is not None and expected_revision != row.revision:
        raise BehaviorError(409, "stale", "This behavior changed since you opened it: reload and retry.")
    if row.is_default and fields.owner_group_id is not None:
        raise BehaviorError(422, "default_has_no_team", "The default behavior applies to every team.", "owner_group_id")
    if not row.is_default:
        if fields.owner_group_id is None:
            raise BehaviorError(422, "team_required", "Choose the team this behavior applies to.", "owner_group_id")
        await _require_team(db, fields.owner_group_id)
        others = [r for r in await rows(db, organization_id) if r.id != row.id]
        if any(r.owner_group_id == fields.owner_group_id for r in others):
            raise BehaviorError(
                409, "team_taken", "This team already has a ticket behavior: edit it.", "owner_group_id"
            )
        row.owner_group_id = fields.owner_group_id
        row.name = fields.name.strip()
    _validate(fields, is_default=bool(row.is_default))
    row.integration = fields.integration.strip()
    row.project = fields.project.strip()
    row.repository_mode = fields.repository_mode
    row.repository = fields.repository.strip()
    row.sync = fields.sync.model_dump(mode="json")
    row.revision = (row.revision or 0) + 1
    row.author_user_id = author_user_id
    try:
        async with db.begin_nested():
            await db.flush()
    except IntegrityError as exc:
        raise BehaviorError(409, "team_taken", "This team already has a ticket behavior: edit it.") from exc
    return row


async def delete(db: AsyncSession, organization_id: uuid.UUID, behavior_id: uuid.UUID) -> None:
    """Delete one team behaviour (the caller commits); the Default answers 409 ``default_undeletable``."""
    row = await get(db, organization_id, behavior_id)
    if row.is_default:
        raise BehaviorError(
            409,
            "default_undeletable",
            "The default behavior cannot be deleted: it takes every case no team behavior takes.",
        )
    await db.delete(row)
    await db.flush()


def fields_of(row: TicketBehavior) -> TicketBehaviorFields:
    """The editable fields of *row* (an update that changes one field sends the rest as they are)."""
    try:
        sync = TicketingSync.model_validate(row.sync or {})
    except ValidationError:
        sync = TicketingSync()
    return TicketBehaviorFields(
        name=row.name or "",
        owner_group_id=row.owner_group_id,
        integration=row.integration or "",
        project=row.project or "",
        repository_mode=row.repository_mode or "fixed",
        repository=row.repository or "",
        sync=sync,
    )


def serialize(row: TicketBehavior, *, group_name: str = "") -> dict[str, Any]:
    """One behaviour as the API and the agent tools answer it."""
    b = _behavior(row)
    return {
        "id": str(row.id),
        "key": b.id,
        "is_default": b.is_default,
        "name": b.name,
        "owner_group_id": b.owner_group or None,
        "owner_group_name": group_name or None,
        "integration": b.integration,
        "project": b.project,
        "repository_mode": b.repository_mode,
        "repository": b.repository,
        "sync": b.sync.model_dump(mode="json"),
        "configured": b.configured,
        "revision": row.revision,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
