# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Open decisions never wait on a group nobody can answer for (#4799).

A ``needs_human`` work item addressed to groups stores their ids in
``work_items.waits_for_group_ids`` (#1748): a JSON column with no foreign key,
resolved once at the write. A group deleted, or left with no active member,
silently orphaned every open decision routed to it.

Every path that deletes a group or removes a membership calls
:func:`reroute_off_groups` with the groups that can no longer answer
(:func:`groups_without_active_member` finds them after a removal). Each open
decision routed to one of them is re-addressed, in order, to:

1. its other recipient groups that still have an active member;
2. the CTEM ``decide`` groups with notify on and an active member
   (``ctem_access.gate_recipient``), for a decision that waited on groups;
3. the owner of its owner agent's home fleet, when a person owns that fleet;
4. its own user, when that user is an active person;
5. the administrators (no recipient stored): they are notified at once, never
   after the 24-hour unseen sweep.

Each item gets a platform note naming the change; its open ``decisions`` row
follows (recipient and ask), so the "Waiting for you" inbox reads the new
recipient. The caller audits and commits.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.core.json_sql import when_json_parseable
from app.core.utils import safe_uuid
from sqlalchemy import and_, cast, false, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB

logger = logging.getLogger(__name__)

#: The ``notification_source`` of the administrators' bell entry for a decision left with nobody to answer it.
UNREACHABLE_NOTIFICATION_SOURCE = "work_item_decision_unreachable"
#: Decisions named one by one in the administrators' entry; the rest are counted.
LISTED = 10


@dataclass(frozen=True)
class Reroute:
    """Where one open decision went: ``groups``, ``fleet_owner``, ``user`` or ``administrators``."""

    item_id: str
    title: str
    to: str
    user_id: str | None = None
    group_ids: tuple[str, ...] = ()


def routed_to_clause(group_ids: Iterable[Any]) -> Any:
    """SQL: an open ``needs_human`` work item whose ``waits_for_group_ids`` names one of *group_ids*."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    ids = sorted({str(g) for g in group_ids if g})
    if not ids:
        return false()
    named = or_(*(cast(WorkItem.waits_for_group_ids, JSONB).has_key(i) for i in ids))
    return and_(
        WorkItem.needs_human.is_(True),
        WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
        WorkItem.waits_for_group_ids.is_not(None),
        when_json_parseable(WorkItem.waits_for_group_ids, named),
    )


async def count_routed_to(db: Any, group_id: Any) -> int:
    """How many open decisions wait on *group_id*."""
    from app.models.work_item import WorkItem
    from sqlalchemy import func

    return int((await db.execute(select(func.count(WorkItem.id)).where(routed_to_clause([group_id])))).scalar() or 0)


async def groups_with_active_member(db: Any, group_ids: Iterable[Any]) -> set[str]:
    """The ids among *group_ids* (as strings) that have at least one active member."""
    from app.models.group import GroupMember
    from app.models.user import User

    gids = [g for g in (safe_uuid(str(x)) for x in group_ids) if g is not None]
    if not gids:
        return set()
    rows = await db.execute(
        select(GroupMember.group_id)
        .join(User, User.id == GroupMember.user_id)
        .where(GroupMember.group_id.in_(gids), User.is_active.is_(True))
        .distinct()
    )
    return {str(g) for g in rows.scalars().all()}


async def groups_without_active_member(db: Any, group_ids: Iterable[Any]) -> set[str]:
    """The ids among *group_ids* left with no active member (read after the removal is flushed)."""
    ids = {str(g) for g in group_ids if g}
    if not ids:
        return set()
    return ids - await groups_with_active_member(db, ids)


async def _ctem_groups(db: Any, dead: set[str]) -> list[str]:
    from app.services import ctem_access
    from app.services.work_item_recipient import group_refs

    refs = group_refs(await ctem_access.gate_recipient(db)) or []
    return [g for g in refs if g not in dead]


async def _fleet_owner(db: Any, owner_agent_id: Any) -> uuid.UUID | None:
    from app.services.work_item_recipient import (_agent, _home_fleet,
                                                  _persons_fleet_owner)

    agent = await _agent(db, safe_uuid(str(owner_agent_id)) if owner_agent_id else None)
    if agent is None:
        return None
    try:
        return _persons_fleet_owner(await _home_fleet(db, agent))
    except Exception:  # unreadable: the next step applies, never a widening
        logger.info("group reroute: home fleet of agent %s unreadable", owner_agent_id, exc_info=True)
        return None


async def _active_person(db: Any, user_id: Any) -> uuid.UUID | None:
    from app.models.user import User

    uid = safe_uuid(str(user_id)) if user_id else None
    if uid is None:
        return None
    active = (await db.execute(select(User.is_active).where(User.id == uid))).scalar_one_or_none()
    return uid if active else None


async def next_recipient(db: Any, item: Any, dead: set[str]) -> tuple[str, uuid.UUID | None, list[str] | None]:
    """``(to, waits_for_user_id, waits_for_group_ids)`` for *item* once *dead* groups cannot answer."""
    kept = [str(g) for g in (item.waits_for_group_ids or []) if str(g) not in dead]
    live = await groups_with_active_member(db, kept)
    kept = [g for g in kept if g in live]
    if kept:
        return "groups", None, kept
    ctem = await _ctem_groups(db, dead)
    if ctem:
        return "groups", None, ctem
    owner = await _active_person(db, await _fleet_owner(db, getattr(item, "owner_agent_id", None)))
    if owner is not None:
        return "fleet_owner", owner, None
    user = await _active_person(db, getattr(item, "user_id", None))
    if user is not None:
        return "user", user, None
    return "administrators", None, None


def _note(to: str, user_id: Any, group_ids: Sequence[str] | None, why: str) -> str:
    target = {
        "groups": f"group(s) {', '.join(group_ids or [])}",
        "fleet_owner": f"the fleet owner {user_id}",
        "user": f"its user {user_id}",
        "administrators": "the administrators (nobody else can answer it)",
    }[to]
    return f"Decision rerouted to {target}: {why} (#4799)."


#: The ``decisions.recipient`` every active administrator's inbox reads (``decision_inbox.recipients_of``).
ADMINS_RECIPIENT = "admins"


def decision_recipient(to: str, opened_recipient: str) -> str:
    """The open decision's recipient after a reroute to *to* (pure).

    A decision that fell to the administrators is addressed to them, never to
    the item's inactive user the default opening would name.
    """
    return ADMINS_RECIPIENT if to == "administrators" else opened_recipient


def _sync_open_decision(db: Any, item: Any, to: str) -> Any:
    """The open ``decisions`` row of *item* follows its new recipient (the flush hook only rewrites the ask)."""
    from app.models.decision import Decision
    from app.models.decision_hooks import work_item_opening

    _kind, ask, opened, deadline = work_item_opening(item)
    recipient = decision_recipient(to, opened)
    return db.execute(
        update(Decision)
        .where(Decision.source_type == "work_item", Decision.source_id == item.id, Decision.status == "open")
        .values(ask=ask, recipient=recipient, deadline=deadline, updated_at=datetime.now(UTC))
    )


async def sync_open_decision(db: Any, item: Any, to: str) -> None:
    """Public form of :func:`_sync_open_decision`: the open ``decisions`` row of *item* follows its re-address.

    Any module that changes ``waits_for_user_id`` / ``waits_for_group_ids`` of an open ``needs_human`` item
    calls it after the change, so the decisions inbox reads the same recipient as the work item (#5151).
    """
    await _sync_open_decision(db, item, to)


async def reroute_off_groups(
    db: Any, group_ids: Iterable[Any], *, why: str, now: datetime | None = None, notify: bool = True
) -> list[Reroute]:
    """Re-address every open decision waiting on *group_ids*; the reroutes, in item order.

    The items are locked (``FOR UPDATE``). Decisions that fall to the
    administrators notify them at once (*notify*). Never commits.
    """
    from app.models.work_item import WorkItem
    from app.services.work_item_case_decision_fold import prepend_note

    dead = {str(g) for g in group_ids if g}
    if not dead:
        return []
    now = now or datetime.now(UTC)
    items = (
        (
            await db.execute(
                select(WorkItem).where(routed_to_clause(dead)).order_by(WorkItem.created_at).with_for_update()
            )
        )
        .scalars()
        .all()
    )
    done: list[Reroute] = []
    for item in items:
        to, user_id, groups = await next_recipient(db, item, dead)
        item.waits_for_user_id = user_id
        item.waits_for_group_ids = groups
        prepend_note(item, _note(to, user_id, groups, why), now)
        await db.flush()
        try:
            await _sync_open_decision(db, item, to)
        except Exception:  # a database without the decisions store: the work item alone is the record
            logger.info("group reroute: decision row of %s not updated", item.id, exc_info=True)
        done.append(
            Reroute(
                item_id=str(item.id),
                title=str(item.title or ""),
                to=to,
                user_id=str(user_id) if user_id else None,
                group_ids=tuple(groups or ()),
            )
        )
    if notify:
        await notify_admins_unreachable(db, [r for r in done if r.to == "administrators"], why=why)
    if done:
        logger.info("group reroute: %d open decision(s) rerouted off %s (%s)", len(done), sorted(dead), why)
    return done


async def reroute_emptied_groups(db: Any, group_ids: Iterable[Any], *, why: str) -> dict[str, list[Reroute]]:
    """Reroute the open decisions of the groups among *group_ids* left with no active member.

    Flushes first, so a removal of this transaction is seen. Answers the
    reroutes per group that moved at least one decision; never commits.
    """
    await db.flush()
    out: dict[str, list[Reroute]] = {}
    for gid in sorted(await groups_without_active_member(db, group_ids)):
        moved = await reroute_off_groups(db, [gid], why=why)
        if moved:
            out[gid] = moved
    return out


def unreachable_entry(reroutes: Sequence[Reroute], *, why: str) -> dict[str, Any]:
    """The administrators' bell entry for decisions left with nobody else to answer them (pure)."""
    from app.services.decision_links import work_item_link

    items = [{"id": r.item_id, "title": r.title, "path": work_item_link(r.item_id)} for r in reroutes]
    if len(reroutes) == 1:
        return {
            "title": f"A decision has nobody to answer it: {reroutes[0].title[:300]}",
            "summary": f"It was routed to the administrators because {why}. Answer it or name an active recipient.",
            "path": items[0]["path"],
            "work_items": items,
        }
    lines = [f"- {r.title[:120]}: {work_item_link(r.item_id)}" for r in reroutes[:LISTED]]
    if len(reroutes) > LISTED:
        lines.append(f"- and {len(reroutes) - LISTED} more")
    return {
        "title": f"{len(reroutes)} decisions have nobody to answer them",
        "summary": f"They were routed to the administrators because {why}. Answer each or name an active recipient.\n"
        + "\n".join(lines),
        "path": "/tasks/work-items",
        "work_items": items,
    }


async def notify_admins_unreachable(db: Any, reroutes: Sequence[Reroute], *, why: str) -> list[str]:
    """One bell entry per active administrator naming *reroutes*; who was told. Never raises."""
    if not reroutes:
        return []
    from app.services.notify import notify_web_user
    from app.services.work_item_decision_reach import _admin_ids

    entry = unreachable_entry(reroutes, why=why)
    told: list[str] = []
    try:
        for admin_id in await _admin_ids(db):
            await notify_web_user(
                db,
                admin_id,
                title=entry["title"],
                summary=entry["summary"],
                source_label="Work items",
                extra_data={
                    "notification_source": UNREACHABLE_NOTIFICATION_SOURCE,
                    "path": entry["path"],
                    "work_item_ids": [w["id"] for w in entry["work_items"]],
                    "work_items": entry["work_items"],
                },
            )
            told.append(admin_id)
    except Exception:  # a failed bell never loses the reroute itself
        logger.warning("group reroute: administrators not notified", exc_info=True)
    return told


def audit_details(reroutes: Sequence[Reroute]) -> dict[str, Any]:
    """The ``details`` of the audit row of a reroute."""
    return {
        "rerouted_decisions": [
            {"work_item_id": r.item_id, "to": r.to, "user_id": r.user_id, "group_ids": list(r.group_ids)}
            for r in reroutes
        ]
    }


__all__ = [
    "ADMINS_RECIPIENT",
    "UNREACHABLE_NOTIFICATION_SOURCE",
    "Reroute",
    "audit_details",
    "count_routed_to",
    "decision_recipient",
    "groups_with_active_member",
    "groups_without_active_member",
    "next_recipient",
    "notify_admins_unreachable",
    "reroute_emptied_groups",
    "reroute_off_groups",
    "routed_to_clause",
    "unreachable_entry",
]
