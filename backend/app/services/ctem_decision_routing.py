# SPDX-License-Identifier: Apache-2.0

"""Who a decision card of a CTEM case goes to (#5151, Sam 12 Dec 2026).

Every decision card of a case goes to the case owner. The chain, first match wins:

1. the case owner is a team (``owner_group_id``, #5271: no person owner) whose group
   grants decide: every member of the group gets the card (``group:<id>``), the first
   answer decides for all;
2. the case owner is a person who may decide (``ctem.cases.decide``): that person;
3. the owning team does not grant decide: its members who hold decide (the team's
   only decider, or the group when several of its members decide);
4. else the **Decision fallback** of the Response tab (a user or a group holding
   decide; ``case_decision_fallback`` on the organization profile);
5. else the CTEM Operators (the groups granting decide, ``ctem_access.gate_recipient``).

From step 3 on the case is flagged "owner can't decide" (:attr:`DecisionRoute.owner_cannot_decide`).

An administrator's pin of the case owner (an ``owner`` event by a person) is kept
by every re-route: the routing never moves a pinned owner, it only routes its cards.
An owner change moves the pending cards of the case to the new recipient, damped:
a card that moved less than :data:`DAMPING` ago stays where it is, so a flapping
owner never bounces a card between inboxes.

The pure functions decide; :func:`route_decision` reads the facts and answers the
``recipient`` text ``create_work_item`` takes.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

#: The capability that lets a person answer a case decision (role capability of #5157; today the ``decide`` right).
DECIDE_CAPABILITY = "ctem.cases.decide"
#: A card moved by an owner change stays put this long before it may move again (damping).
DAMPING = timedelta(minutes=30)
#: The case flag of a case whose owner cannot decide.
OWNER_CANNOT_DECIDE = "owner_cannot_decide"

#: Where a route came from, in chain order.
VIA_GROUP_OWNER = "group_owner"
VIA_OWNER = "owner"
VIA_OWNING_GROUP_DECIDERS = "owning_group_deciders"
VIA_FALLBACK = "decision_fallback"
VIA_OPERATORS = "ctem_operators"
VIA_NONE = "none"


@dataclass(frozen=True)
class DecisionRoute:
    """The recipient of a case's decision cards and how it was found."""

    user_id: uuid.UUID | None = None
    group_ids: tuple[str, ...] = ()
    via: str = VIA_NONE

    @property
    def owner_cannot_decide(self) -> bool:
        """Whether the case owner could not take its own cards (steps 3 to 5)."""
        return self.via in (VIA_OWNING_GROUP_DECIDERS, VIA_FALLBACK, VIA_OPERATORS)

    @property
    def recipient(self) -> str | None:
        """The ``recipient`` text of ``create_work_item``: ``group:<id>`` list, a user id, or ``None``."""
        if self.group_ids:
            return ",".join(f"group:{g}" for g in self.group_ids)
        return str(self.user_id) if self.user_id is not None else None


@dataclass(frozen=True)
class Fallback:
    """The Decision fallback of the Response tab: one user or one group, by id."""

    user_id: uuid.UUID | None = None
    group_id: uuid.UUID | None = None

    @property
    def empty(self) -> bool:
        return self.user_id is None and self.group_id is None


def parse_fallback(value: object) -> Fallback:
    """The stored ``case_decision_fallback`` (pure): ``user:<uuid>`` or ``group:<uuid>``; anything else is empty."""
    text = str(value or "").strip()
    kind, _, raw = text.partition(":")
    try:
        ident = uuid.UUID(raw.strip())
    except ValueError:
        return Fallback()
    if kind.strip().lower() == "user":
        return Fallback(user_id=ident)
    if kind.strip().lower() == "group":
        return Fallback(group_id=ident)
    return Fallback()


def pick_route(
    *,
    owner_user_id: uuid.UUID | None,
    owner_group_id: uuid.UUID | None,
    owner_decides: bool,
    owning_group_deciders: Sequence[uuid.UUID],
    fallback: Fallback,
    fallback_decides: bool,
    operators: Sequence[str],
) -> DecisionRoute:
    """The :class:`DecisionRoute` of a case (pure, #5151): the chain of the module docstring.

    One owner (#5271): *owner_group_id* (a team) or *owner_user_id* (a person), never both;
    *owner_decides* whether that owner may decide (a team: its group grants decide);
    *owning_group_deciders* the active members of the owning team who may decide; *fallback_decides*
    whether the fallback still holds decide (a fallback that lost it is skipped); *operators* the
    group ids of the CTEM Operators (groups granting decide with an active member).
    """
    deciders = list(dict.fromkeys(owning_group_deciders))
    if owner_group_id is not None and owner_decides:
        # A team owner whose group decides: every member gets the card, the first answer decides.
        return DecisionRoute(group_ids=(str(owner_group_id),), via=VIA_GROUP_OWNER)
    if owner_group_id is None and owner_user_id is not None and owner_decides:
        return DecisionRoute(user_id=owner_user_id, via=VIA_OWNER)
    if owner_group_id is not None and deciders:
        if len(deciders) == 1:
            return DecisionRoute(user_id=deciders[0], via=VIA_OWNING_GROUP_DECIDERS)
        # Several deciders in the owning team: the group gets it, any member who decides answers first.
        return DecisionRoute(group_ids=(str(owner_group_id),), via=VIA_OWNING_GROUP_DECIDERS)
    if not fallback.empty and fallback_decides:
        if fallback.group_id is not None:
            return DecisionRoute(group_ids=(str(fallback.group_id),), via=VIA_FALLBACK)
        return DecisionRoute(user_id=fallback.user_id, via=VIA_FALLBACK)
    if operators:
        return DecisionRoute(group_ids=tuple(operators), via=VIA_OPERATORS)
    return DecisionRoute()


def owner_pinned(events: Iterable[Any], *, system_actor: str = "system") -> bool:
    """Whether a person set the case owner (pure): an ``owner`` event by another actor than the system.

    A pinned owner survives every re-route: the sweep never rewrites it (``route_open_cases``), and its
    decision cards follow it.
    """
    for event in events:
        if getattr(event, "kind", None) == "owner" and str(getattr(event, "actor", "") or "") not in ("", system_actor):
            return True
    return False


def may_move(last_moved_at: datetime | None, now: datetime, *, damping: timedelta = DAMPING) -> bool:
    """Whether a pending card may move to the new owner now (pure): never moved, or moved before the damping."""
    return last_moved_at is None or now - last_moved_at >= damping


def first_answer_closes(answers: Sequence[Any]) -> Any:
    """The answer that decides a card sent to a group (pure): the earliest by its ``at``; ``None`` without one."""
    dated = [a for a in answers if getattr(a, "at", None) is not None]
    return min(dated, key=lambda a: a.at) if dated else None


async def _decides(db: Any, user_id: uuid.UUID | None) -> bool:
    from app.services import ctem_access

    return user_id is not None and await ctem_access.may_decide(db, user_id)


async def _group_deciders(db: Any, group_id: uuid.UUID | None) -> list[uuid.UUID]:
    """The active managers, then members, of *group_id* who may decide (#5271: who acts for a team owner)."""
    if group_id is None:
        return []
    from app.services.ctem_case_owner import team_member_ids

    return [uid for uid in await team_member_ids(db, group_id) if await _decides(db, uid)]


async def _grants_decide(db: Any, group_id: uuid.UUID) -> bool:
    """Whether *group_id* carries a role with ``ctem.cases.decide`` (#5157: a role capability, not a group field)."""
    from app.models.group import Group
    from app.services.ctem_access import decide_groups_query

    row = (await db.execute(decide_groups_query().where(Group.id == group_id))).first()
    return row is not None


async def decision_fallback(db: Any, organization_id: uuid.UUID | None) -> Fallback:
    """The ``case_decision_fallback`` of *organization_id*'s profile; empty when unread or unset."""
    from collections.abc import Mapping

    from app.services.domain_settings import stored_profile
    from app.services.organization.profile import current_version

    try:
        async with db.begin_nested():
            row = await current_version(db, organization_id)
    except Exception:
        logger.info("CTEM decision fallback unavailable", exc_info=True)
        return Fallback()
    profile = await stored_profile(db, row)
    return parse_fallback(profile.get("case_decision_fallback") if isinstance(profile, Mapping) else None)


#: The payload key a pending decision card keeps the time of its last move under (damping).
MOVED_AT_KEY = "decision_routed_at"


def card_target(route: DecisionRoute) -> tuple[uuid.UUID | None, list[str] | None]:
    """``(waits_for_user_id, waits_for_group_ids)`` of a card sent along *route* (pure)."""
    if route.group_ids:
        return None, list(route.group_ids)
    return route.user_id, None


def _moved_at(payload: object) -> datetime | None:
    raw = payload.get(MOVED_AT_KEY) if isinstance(payload, dict) else None
    try:
        return datetime.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None


async def move_pending_cards(db: Any, case: Any, *, now: datetime) -> int:
    """Re-address the open decision cards of *case* to its current route; how many moved. Never commits.

    Called after an owner change. A card already addressed to the route stays; a card moved less than
    :data:`DAMPING` ago stays where it is (no bounce between inboxes on a flapping owner). An empty
    route moves nothing: the card keeps its recipient rather than falling to nobody. A failed read or
    move is logged and moves nothing: an owner change never fails on decision routing (the moves run
    in a savepoint, so a failed read leaves the caller's transaction usable).
    """
    try:
        async with db.begin_nested():
            return await _move_pending_cards(db, case, now=now)
    except Exception:  # never fails the owner change: the cards keep their recipient
        logger.warning("CTEM decision cards not moved", exc_info=True)
        return 0


async def _move_pending_cards(db: Any, case: Any, *, now: datetime) -> int:
    from sqlalchemy import select

    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.work_item_case_decision_fold import prepend_note
    from app.services.work_item_group_reroute import sync_open_decision

    route = await route_decision(db, case)
    if not route.recipient:
        return 0
    user_id, group_ids = card_target(route)
    items = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.correlation_key == f"ctem:remediation:{case.id}",
                    WorkItem.needs_human.is_(True),
                    WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    moved = 0
    for item in items:
        same = item.waits_for_user_id == user_id and list(item.waits_for_group_ids or []) == list(group_ids or [])
        if same or not may_move(_moved_at(item.payload), now):
            continue
        item.waits_for_user_id = user_id
        item.waits_for_group_ids = group_ids
        item.payload = {**(item.payload or {}), MOVED_AT_KEY: now.isoformat()}
        prepend_note(item, f"Decision moved with the case owner to {route.recipient} ({route.via}, #5151).", now)
        await db.flush()
        try:
            async with db.begin_nested():
                # The decisions inbox reads the ``decisions`` row, which the flush hook never re-addresses.
                await sync_open_decision(db, item, "groups" if group_ids else "user")
        except Exception:  # a database without the decisions store: the work item alone is the record
            logger.info("CTEM decision row of %s not updated", item.id, exc_info=True)
        moved += 1
    return moved


async def route_decision(db: Any, case: Any) -> DecisionRoute:
    """The :class:`DecisionRoute` of *case*'s decision cards; an empty route when the reads fail (today's routing)."""
    from app.services import ctem_access
    from app.services.work_item_recipient import group_refs

    try:
        owner = getattr(case, "owner_user_id", None)
        group = getattr(case, "owner_group_id", None)
        fallback = await decision_fallback(db, getattr(case, "organization_id", None))
        if fallback.group_id is not None:
            fallback_decides = await _grants_decide(db, fallback.group_id)
        else:
            fallback_decides = await _decides(db, fallback.user_id)
        # One owner (#5271): a team decides when its group grants decide, a person by their own right.
        owner_decides = await _grants_decide(db, group) if group is not None else await _decides(db, owner)
        return pick_route(
            owner_user_id=owner,
            owner_group_id=group,
            owner_decides=owner_decides,
            owning_group_deciders=await _group_deciders(db, group),
            fallback=fallback,
            fallback_decides=fallback_decides,
            operators=group_refs(await ctem_access.gate_recipient(db)) or [],
        )
    except Exception:  # never fails a decision: today's routing applies
        logger.warning("CTEM decision routing unavailable", exc_info=True)
        return DecisionRoute()
