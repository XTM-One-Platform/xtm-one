# SPDX-License-Identifier: Apache-2.0

"""Who reads and who acts on the organization's CTEM signals and cases.

An administrator reads every signal and case of the organization and acts on
them. Anyone else reaches CTEM only through the CTEM capabilities of a role one
of their groups carries (#5157; before it, a group field, #2441); without one
there is no CTEM at all: no menu, no signal or case API (403), no CTEM agent
tool and no ``ctem_signal.*`` trigger. Two built-in roles and two built-in
groups are seeded in XTM One (``services/ctem_groups.py``): the "CTEM Viewer"
role carried by "CTEM Viewers" (every account) and the "CTEM Operator" role
carried by "CTEM Operators" (empty).

The capabilities (``services/capabilities.CTEM_CAPABILITIES``):

* ``ctem.signals.view`` and ``ctem.cases.view``: read the system signals and
  every case of the organization as an administrator does (lists, case page,
  loop trace, history). Nothing more: a write on what they show is refused.
* ``ctem.cases.decide``: signal triage, case state changes and the answer to a
  case's decisions. A card goes to every decide holder it is routed to; the
  first answer closes it for all.

The levels this module answers keep their names: ``view`` (a view capability,
no decide), ``decide`` (``ctem.cases.decide``), ``admin``. This module is the
ONE reader of the CTEM capabilities; a second reader is a defect findable by
grep, as for ``group_ai_access``. An agent acts with the rights of the person
it acts for, so the tools and the event delivery ask the same functions with
that person's id.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Literal

from app.core.json_sql import when_json_parseable
from app.models.group import Group, GroupMember
from app.models.role import GroupRole, Role
from app.services.capabilities import (CTEM_CASES_DECIDE, CTEM_CASES_VIEW,
                                       CTEM_SIGNALS_VIEW, ctem_capabilities_of)
from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import JSONB

logger = logging.getLogger(__name__)

Level = Literal["admin", "decide", "view"]

#: The capabilities that let a person read CTEM at all.
VIEW_CAPABILITIES: frozenset[str] = frozenset({CTEM_SIGNALS_VIEW, CTEM_CASES_VIEW})

#: What a person holding a view capability only is told when they try to act.
VIEW_ONLY_MESSAGE = "Your CTEM access is read only: the capability ctem.cases.decide is needed to change this."

#: What a person with no CTEM capability is told (#2441, #5157).
NO_ACCESS_MESSAGE = "You have no CTEM access: an administrator gives one of your groups a role with a CTEM capability."


def _as_uuid(value: object) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


async def _user(db: Any, user: object) -> Any:
    """*user* when it already is a user row, else the row of that id (``None`` when unknown)."""
    if hasattr(user, "is_admin"):
        return user
    person = _as_uuid(user)
    if person is None:
        return None
    from app.models.user import User

    try:
        return await db.get(User, person)
    except Exception:  # unreadable: no right is read for them (never a widening)
        logger.warning("CTEM access: user %s unreadable", person, exc_info=True)
        return None


async def capabilities(db: Any, user_id: object) -> frozenset[str]:
    """The CTEM capabilities the roles of *user_id*'s groups carry; empty when unreadable (fails closed)."""
    person = _as_uuid(user_id)
    if person is None:
        return frozenset()
    try:
        return await ctem_capabilities_of(db, person)
    except Exception:  # unreadable is no right: refuse, never widen
        logger.warning("CTEM access: capabilities of %s unreadable", person, exc_info=True)
        return frozenset()


async def group_right(db: Any, user_id: object) -> str | None:
    """The CTEM level the roles of *user_id*'s groups give: ``decide``, ``view`` or ``None``."""
    held = await capabilities(db, user_id)
    if CTEM_CASES_DECIDE in held:
        return "decide"
    if held & VIEW_CAPABILITIES:
        return "view"
    return None


async def holds_ctem_capability(db: Any, user: object, capability: str) -> bool:
    """Whether *user* (a row or an id) holds the CTEM *capability*; an administrator holds every one.

    The helper the decision routing reads (#5151: who may receive a case decision card).
    """
    row = await _user(db, user)
    if row is None or not bool(getattr(row, "is_active", True)):
        return False
    if bool(getattr(row, "is_admin", False)):
        return True
    held = await capabilities(db, getattr(row, "id", None))
    # A decide holder reads what they decide on.
    return capability in held or (capability in VIEW_CAPABILITIES and CTEM_CASES_DECIDE in held)


async def level(db: Any, user: object) -> Level | None:
    """``admin``, ``decide``, ``view`` or ``None`` (no CTEM access, #2441)."""
    row = await _user(db, user)
    if row is None:
        return None
    if bool(getattr(row, "is_admin", False)):
        return "admin"
    right = await group_right(db, getattr(row, "id", None))
    return right  # type: ignore[return-value]


async def reads_organization(db: Any, user: object) -> bool:
    """Whether *user* reads every signal and case of the organization (administrator, view or decide)."""
    return await level(db, user) is not None


async def may_decide(db: Any, user: object) -> bool:
    """Whether *user* acts on what the organization-wide read shows (administrator or decide)."""
    return await level(db, user) in ("admin", "decide")


class NoCtemAccessError(PermissionError):
    """The person holds no CTEM capability (#2441): every signal and case read or write is refused."""


async def signal_reader(db: Any, user: object) -> str | None:
    """The ``recorded_by`` filter of a signal read: ``None`` (the organization) for a person with a right.

    Raises :class:`NoCtemAccessError` without one (#2441): there is no own-signals fallback any more.
    """
    if await reads_organization(db, user):
        return None
    raise NoCtemAccessError(NO_ACCESS_MESSAGE)


def decide_groups_query() -> Any:
    """The groups carrying a role with ``ctem.cases.decide``: ``SELECT groups.id, groups.name``, by name."""
    carries_decide = when_json_parseable(
        Role.capabilities,
        cast(Role.capabilities, JSONB).contains(cast(func.to_jsonb(CTEM_CASES_DECIDE), JSONB)),
    )
    deciding = (
        select(GroupRole.id)
        .join(Role, Role.id == GroupRole.role_id)
        .where(GroupRole.group_id == Group.id, carries_decide)
        .exists()
    )
    return select(Group.id, Group.name).where(deciding).order_by(Group.name)


async def gate_recipient(db: Any) -> str | None:
    """The work item ``recipient`` a case gate of a company fleet waits for (#1748, #5157).

    ``group:<id>`` for every group carrying a role with ``ctem.cases.decide``
    and at least one active member, comma-separated; ``None`` when there is
    none: the routing of the person the run acts for applies, never every
    administrator (#2441: the seeded "CTEM Operators" starts empty).
    """
    from app.models.user import User

    try:
        active_member = (
            select(GroupMember.id)
            .join(User, User.id == GroupMember.user_id)
            .where(GroupMember.group_id == Group.id, User.is_active.is_(True))
            .exists()
        )
        rows = await db.execute(decide_groups_query().where(active_member))
        ids = [str(r[0]) for r in rows.all()]
    except Exception:  # unreadable: today's routing, never a widening
        logger.warning("CTEM access: decide groups unreadable", exc_info=True)
        return None
    return ",".join(f"group:{i}" for i in ids) or None


async def signal_writer(db: Any, user: object) -> str | None:
    """The ``recorded_by`` filter of a signal write (triage): ``None`` with decide.

    Raises :class:`NoCtemAccessError` without any right and :class:`PermissionError`
    with a view capability alone (#2441: no own-signals fallback).
    """
    found = await level(db, user)
    if found in ("admin", "decide"):
        return None
    if found == "view":
        raise PermissionError(VIEW_ONLY_MESSAGE)
    raise NoCtemAccessError(NO_ACCESS_MESSAGE)


async def wires_ctem(user_id: object) -> bool:
    """Whether a turn or run acting for *user_id* is offered any CTEM tool (#2441).

    Read once per turn or run, in its own session, before the CTEM groups
    (``ctem``, ``ctem_read``, ``ctem_repair``) and the built-in CTEM agents'
    tools are wired: without a view capability or more, none is. Fails closed.
    """
    from app.core.config import settings
    from app.core.database import async_session

    if settings.is_copilot_like or not user_id:
        return False
    try:
        async with async_session() as db:
            return await level(db, str(user_id)) is not None
    except Exception:
        logger.warning("CTEM access: the right of %s is unreadable, no CTEM tool wired", user_id, exc_info=True)
        return False


async def refusal(db: Any, user: object, *, write: bool) -> str | None:
    """Why *user* may not read (``write`` false) or change CTEM signals and cases, ``None`` when they may.

    The one check the API routes and the agent tools share (#2441), read at call
    time for the person a turn or a background run acts for.
    """
    found = await level(db, user)
    if found is None:
        return NO_ACCESS_MESSAGE
    if write and found == "view":
        return VIEW_ONLY_MESSAGE
    return None
