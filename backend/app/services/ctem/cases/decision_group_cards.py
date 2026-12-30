# SPDX-License-Identifier: Apache-2.0

"""The card that groups the same decision of several cases."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import decision_notes
from app.services.ctem.scoping import stale_decisions

#: The key prefix of a grouped decision item.
GROUP_PREFIX = "ctem:group:"


#: The first-measure kind: a control_decay case of an asset with no test evidence yet (#2352).
FIRST_MEASURE = "first_measure"


#: The answer options of a group card.
APPROVE_ALL = "approve_all"


APPROVE_SELECTED = "approve_selected"


DECLINE_ALL = "decline_all"


LATER = "later"


CASE_DECLINE = "decline"


#: The option keys "decline all" maps to, first found in the members' shared option set.
DECLINE_KEYS: tuple[str, ...] = (CASE_DECLINE, "do_not_run", "reject", "park")


_CONTEXT_CHARS = 800


_QUESTIONS: dict[str, str] = {
    FIRST_MEASURE: "Answer {n} first-measure decision(s), each with the option recommended for its case?",
}


_ASKS: dict[str, str] = {
    FIRST_MEASURE: (
        "Each case asks how to measure one asset that has no test evidence yet. "
        "Approve answers each case with its recommended option, shown after its title."
    ),
}


def is_group_key(correlation_key: object) -> bool:
    """Whether *correlation_key* names a grouped decision (pure)."""
    return isinstance(correlation_key, str) and correlation_key.startswith(GROUP_PREFIX)


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def decline_key(option_keys: Sequence[str] | None) -> str | None:
    """The option "decline all" gives every member: the first of :data:`DECLINE_KEYS` the set offers (pure).

    ``None`` for an option set with none of them. A legacy group, whose set was
    never stored, keeps the binary ``decline``.
    """
    if option_keys is None:
        return CASE_DECLINE
    offered = {k.casefold(): k for k in option_keys}
    return next((offered[k.casefold()] for k in DECLINE_KEYS if k.casefold() in offered), None)


def earliest_due(members: Sequence[Mapping[str, Any]]) -> datetime | None:
    """The earliest ``due_at`` of the members, ``None`` when none has one (pure)."""
    dues = [d for d in (_parse(m.get("due_at")) for m in members) if d is not None]
    return min(dues) if dues else None


def build_ask(
    kind: str,
    members: Sequence[Mapping[str, Any]],
    *,
    cases_url: str | None = None,
    option_keys: Sequence[str] | None = None,
) -> dict[str, Any]:
    """The card of a group: the count, the priority mix, each case with its recommended option, the options (pure).

    "Decline all" is offered only when the members' option set has a decline
    option (:func:`decline_key`).
    """
    n = len(members)
    mix: dict[str, int] = {}
    for member in members:
        mix[str(member.get("severity") or "unrated")] = mix.get(str(member.get("severity") or "unrated"), 0) + 1
    mix_text = ", ".join(f"{count} {sev}" for sev, count in sorted(mix.items()))
    lead = f"{n} case(s) ({mix_text}). {_ASKS.get(kind, '')}".strip()
    # The card shows the head of the list; the numbers past it follow the same order on the cases list.
    lines: list[str] = []
    used = len(lead) + 2
    for index, member in enumerate(members):
        line = f"{index + 1}. {member.get('title') or 'case'}".rstrip()
        if member.get("recommended_label"):
            line = f"{line}: {member['recommended_label']}"
        if used + len(line) + 1 > _CONTEXT_CHARS - 40:
            lines.append(f"- and {n - index} more on the cases list")
            break
        lines.append(line)
        used += len(line) + 1
    ask: dict[str, Any] = {
        "question": _QUESTIONS.get(kind, "Approve the {n} grouped decision(s)?").format(n=n),
        "context": "\n".join([lead, *lines]),
        "options": [
            {
                "key": APPROVE_ALL,
                "label": "Approve all",
                "effect": "Every case of the list is answered with the option shown after its title.",
            },
            {
                "key": APPROVE_SELECTED,
                "label": "Approve selected",
                "effect": "Name the case numbers shown on this card (e.g. 1, 4, 7-9): only those are answered "
                "with their option; the rest stay in this decision and the card then lists the next ones.",
            },
            *(
                [{"key": DECLINE_ALL, "label": "Decline all", "effect": "Every case is parked with your reason."}]
                if decline_key(option_keys)
                else []
            ),
            {
                "key": LATER,
                "label": "Later",
                "effect": "Nothing runs; the decision keeps waiting.",
                "keeps_waiting": True,
            },
        ],
        "recommendation": APPROVE_ALL,
    }
    if cases_url:
        ask["links"] = [{"label": "Open the cases", "url": cases_url}]
    return ask


async def lock(db: AsyncSession, key: str) -> None:
    """Serialise the join of one group (PostgreSQL; other databases skip it)."""
    try:
        dialect = db.get_bind().dialect.name
    except Exception:  # a session double without a bind
        return
    if dialect != "postgresql":
        return
    from sqlalchemy import text as sql_text

    await db.execute(sql_text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": key})


def _cases_url() -> str | None:
    from app.core.config import settings

    base = (settings.frontend_url or "").rstrip("/")
    return f"{base}/ctem/cases" if base else None


_PRIORITY_RANK = {"urgent": 0, "high": 1, "medium": 2, "low": 3}


def write_group(
    group: Any,
    kind: str,
    recipient: str,
    members: list[dict[str, Any]],
    now: datetime,
    *,
    option_keys: list[str] | None = None,
) -> None:
    """Rewrite the group's title, card, due date, priority and member list from *members*.

    *option_keys* is the option set every member offers; ``None`` on a legacy
    group (opened before #2801), which never stored one.
    """
    payload = dict(group.payload or {})
    spec: dict[str, Any] = {"kind": kind, "recipient": recipient, "members": members}
    if option_keys is not None:
        spec["option_keys"] = option_keys
    payload["group"] = spec
    group.payload = payload
    group.title = f"CTEM: {len(members)} decision(s) grouped ({kind.replace('_', ' ')})"
    group.ask = build_ask(kind, members, cases_url=_cases_url(), option_keys=option_keys)
    group.due_at = earliest_due(members)
    ranks = [_PRIORITY_RANK.get(str(m.get("priority")), 2) for m in members]
    group.priority = next(p for p, r in _PRIORITY_RANK.items() if r == min(ranks or [2]))
    group.last_activity_at = now


#: The result of a group card closed because none of its cases is left to decide (#2816).
EMPTIED_GROUP_RESULT = "No decision left: every case in this grouped decision was closed or deleted."


async def _prune(db: AsyncSession, group: Any, now: datetime) -> bool:
    """Drop the members of *group* whose case item is finished; close it when none is left. Whether it changed.

    A case delete, a purge or a close cancels the case's item but never names the
    group (its key names no case), so the card kept the cancelled members (#2816).
    The caller holds the group's row and commits.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    spec = dict(group.payload or {}).get("group") or {}
    members: list[dict[str, Any]] = [dict(m) for m in spec.get("members") or [] if isinstance(m, Mapping)]
    ids: set[uuid.UUID] = set()
    for m in members:
        try:
            ids.add(uuid.UUID(str(m.get("item_id"))))
        except ValueError:
            continue
    live: set[str] = set()
    if ids:
        await db.flush()  # the items this transaction just cancelled are read as cancelled
        live = {
            str(i)
            for i in (
                await db.execute(
                    select(WorkItem.id).where(WorkItem.id.in_(ids), WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES))
                )
            ).scalars()
        }
    kept = [m for m in members if str(m.get("item_id")) in live]
    if len(kept) == len(members) and kept:
        return False
    if not kept:
        group.status = "cancelled"
        group.needs_human = False
        group.completed_at = now
        group.result = EMPTIED_GROUP_RESULT
        group.last_activity_at = now
        return True
    stored_keys = spec.get("option_keys")
    write_group(
        group,
        str(spec.get("kind") or FIRST_MEASURE),
        str(spec.get("recipient") or ""),
        kept,
        now,
        option_keys=[str(k) for k in stored_keys] if isinstance(stored_keys, list) else None,
    )
    return True


async def prune_groups(db: AsyncSession, group_ids: Sequence[str], *, now: datetime) -> int:
    """Prune the open groups *group_ids* after their members were cancelled (#2816); how many changed.

    Called by ``case_delete.cancel_case_work`` with the groups its cancelled
    items waited on. Each group is locked as :func:`join_group` locks it. The caller commits.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    parsed: list[uuid.UUID] = []
    for raw in sorted({str(g) for g in group_ids}):
        try:
            parsed.append(uuid.UUID(raw))
        except ValueError:
            continue
    changed = 0
    for group_id in parsed:
        key = (await db.execute(select(WorkItem.correlation_key).where(WorkItem.id == group_id))).scalar_one_or_none()
        if not is_group_key(key):
            continue
        await lock(db, str(key))
        group = (
            await db.execute(
                select(WorkItem)
                .where(WorkItem.id == group_id, WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if group is not None and await _prune(db, group, now):
            changed += 1
    return changed


async def locked_group(db: AsyncSession, group_id: uuid.UUID) -> Any:
    """The open group card *group_id*, locked as :func:`join_group` locks it; ``None`` when it is no open group."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    key = (await db.execute(select(WorkItem.correlation_key).where(WorkItem.id == group_id))).scalar_one_or_none()
    if not is_group_key(key):
        return None
    await lock(db, str(key))
    query = select(WorkItem).where(WorkItem.id == group_id, WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES))
    query = query.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(query)).scalar_one_or_none()


def redate_members(group: Any, dues: Mapping[str, datetime | None], now: datetime) -> None:
    """Write the due dates *dues* (per member item id) on the card of *group*, due at its earliest (#7328)."""
    spec = dict(group.payload or {}).get("group") or {}
    members = [dict(m) for m in spec.get("members") or [] if isinstance(m, Mapping)]
    for member in members:
        if (item_id := str(member.get("item_id"))) in dues:
            due = dues[item_id]
            member["due_at"] = due.isoformat() if due else None
    stored_keys = spec.get("option_keys")
    write_group(
        group,
        str(spec.get("kind") or FIRST_MEASURE),
        str(spec.get("recipient") or ""),
        members,
        now,
        option_keys=[str(k) for k in stored_keys] if isinstance(stored_keys, list) else None,
    )


def back_to_own_card(item: Any, group: Any, now: datetime, *, why: str | None = None) -> None:
    """Give a member its own card back: no option of its gate fits the group's answer (#2801), or *why* (#3496)."""
    item.needs_human = True
    item.waits_for_user_id = getattr(group, "waits_for_user_id", None)
    item.waits_for_group_ids = getattr(group, "waits_for_group_ids", None)
    item.status = "blocked"
    item.blocked_on = None
    item.blocked_reason = None
    reason = why or "no option of this case fits its answer"
    note = f"Left the grouped decision {group.id}: {reason}; asked on its own card."
    item.description = f"{note}\n\n{item.description or ''}".rstrip()
    item.last_activity_at = now


def stale_reason(filed: str, current: str) -> str:
    return f"the case was retargeted from {filed} to {current} after this decision was filed for {filed}"


def group_id_of(item: Any) -> uuid.UUID | None:
    """The group a grouped member waits on, from its blocked reason (written by ``create_work_item``)."""
    reason = getattr(item, "blocked_reason", None)
    if not isinstance(reason, str) or not reason.startswith(stale_decisions.GROUPED_REASON_LEAD):
        return None
    try:
        return uuid.UUID(reason[len(stale_decisions.GROUPED_REASON_LEAD) :].strip())
    except ValueError:
        return None


#: The result of a group card closed because every case in it moved to another fixed version (#3496).
RETARGETED_GROUP_RESULT = (
    "No decision left: every case in this grouped decision moved to another fixed version; "
    "each decision is asked again on its own card."
)


async def release_stale_members(db: AsyncSession, items: Sequence[Any], *, now: datetime) -> int:
    """Take the grouped decisions a retarget flagged out of their group card (#3496); how many left.

    Each leaves with its own card back and its retarget note, so the group's
    answer never reaches it. A group left with no member is closed; a mixed
    group keeps its current members and its card is rewritten from them. Each
    group is locked as :func:`join_group` locks it. The writes run under one
    savepoint (``begin_nested``): a database error rolls them back alone and
    leaves the retarget's own transaction usable. The caller commits.
    """
    by_group: dict[uuid.UUID, list[Any]] = {}
    for item in items:
        group_id = group_id_of(item)
        if group_id is not None:
            by_group.setdefault(group_id, []).append(item)
    if not by_group:
        return 0
    async with db.begin_nested():
        return await _release_from_groups(db, by_group, now=now)


async def _release_from_groups(db: AsyncSession, by_group: dict[uuid.UUID, list[Any]], *, now: datetime) -> int:
    """The writes of :func:`release_stale_members`, inside its savepoint."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    released = 0
    for group_id in sorted(by_group, key=str):
        key = (await db.execute(select(WorkItem.correlation_key).where(WorkItem.id == group_id))).scalar_one_or_none()
        if not is_group_key(key):
            continue
        await lock(db, str(key))
        group = (
            await db.execute(
                select(WorkItem)
                .where(WorkItem.id == group_id, WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if group is None:
            continue
        leaving = by_group[group_id]
        gone = {str(i.id) for i in leaving}
        spec = dict(group.payload or {}).get("group") or {}
        members = [dict(m) for m in spec.get("members") or [] if isinstance(m, Mapping)]
        kept = [m for m in members if str(m.get("item_id")) not in gone]
        for item in leaving:
            payload = dict(getattr(item, "payload", None) or {})
            filed = str(payload.get(decision_notes.FILED_FOR_KEY) or "an earlier version")
            back_to_own_card(
                item, group, now, why=stale_reason(filed, str(payload.get(decision_notes.RETARGETED_TO_KEY)))
            )
            released += 1
        if not kept:
            group.status = "cancelled"
            group.needs_human = False
            group.completed_at = now
            group.result = RETARGETED_GROUP_RESULT
            group.last_activity_at = now
            continue
        stored_keys = spec.get("option_keys")
        write_group(
            group,
            str(spec.get("kind") or FIRST_MEASURE),
            str(spec.get("recipient") or ""),
            kept,
            now,
            option_keys=[str(k) for k in stored_keys] if isinstance(stored_keys, list) else None,
        )
    return released
