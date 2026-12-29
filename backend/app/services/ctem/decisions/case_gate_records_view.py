# SPDX-License-Identifier: Apache-2.0

"""The gate decision records of a CTEM case as one viewer reads them (#1518).

Wraps the pure ``ctem_case_gate_records`` with its reads: the gate work items of the
case the viewer may read (``work_item.list_work_items``, the viewer's own
work-item visibility, never a wider one), their ``decisions`` rows, and the
names of the people, groups and agents those rows name. A decision of an item
the viewer may not read is not served; an agent the viewer could not open
elsewhere stays unnamed.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.decision import Decision
from app.models.group import Group
from app.models.user import User
from app.services.ctem.cases import gate_keys
from app.services.ctem.decisions import case_gate_records as gates


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _row(decision: Decision) -> dict[str, Any]:
    return {
        "id": str(decision.id),
        "public_id": decision.public_id,
        "status": decision.status,
        "ask": decision.ask or {},
        "recipient": decision.recipient,
        "answer": decision.answer,
        "answered_by": str(decision.answered_by) if decision.answered_by else None,
        "answered_at": decision.answered_at,
        "surface": decision.surface,
        "deadline": decision.deadline,
        "created_at": decision.created_at,
        # The last write of the row: when a cancelled decision was withdrawn (#4805).
        "updated_at": decision.updated_at,
    }


#: The most items of one key a case read serves (the newest first), as each key's own read did.
PER_KEY = 5
#: The most items of one case the single read below fetches.
CASE_ITEMS_MAX = 500


async def _items_by_key(
    case_id: str, keys: set[str], viewer_id: uuid.UUID, *, open_only: bool = False
) -> dict[str, list[dict[str, Any]]]:
    """The items of *keys* the viewer may read, newest first, at most :data:`PER_KEY` per key.

    One read of the viewer's items whose key is one of *keys* (#3164), an exact ``IN``
    on the indexed key: one ``list_work_items`` per key read the viewer's workspaces ten
    times, and a substring search on the case id scanned every ``ctem:`` item.
    """
    from app.services import work_item as work_item_service

    if not keys:
        return {}
    items = await work_item_service.list_work_items(
        user_id=str(viewer_id),
        correlation_keys=sorted(keys),
        open_only=open_only,
        limit=CASE_ITEMS_MAX,
    )
    by_key: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        key = item.get("correlation_key")
        if key in keys and len(by_key.setdefault(key, [])) < PER_KEY:
            by_key[key].append(item)
    return by_key


async def _gate_items(case_id: str, viewer_id: uuid.UUID) -> list[dict[str, Any]]:
    keys = gate_keys.item_keys(case_id)
    by_key = await _items_by_key(case_id, set(keys), viewer_id)
    return [{**item, "_gate": gate} for key, gate in keys.items() for item in by_key.get(key, [])]


async def _names(db: AsyncSession, ids: dict[str, set[str]], viewer_id: uuid.UUID) -> dict[str, str]:
    names: dict[str, str] = {}
    users = [u for u in (_uuid(i) for i in ids["user"]) if u]
    if users:
        for user_id, full_name, email in (
            await db.execute(select(User.id, User.full_name, User.email).where(User.id.in_(users)))
        ).all():
            names[str(user_id)] = full_name or email
    groups = [g for g in (_uuid(i) for i in ids["group"]) if g]
    if groups:
        for group_id, name in (await db.execute(select(Group.id, Group.name).where(Group.id.in_(groups)))).all():
            names[str(group_id)] = name
    agents = [a for a in (_uuid(i) for i in ids["agent"]) if a]
    if agents:
        from app.api.v1.helpers import caller_visible_filter, get_user_group_ids

        viewer_groups = await get_user_group_ids(db, viewer_id)
        rows = await db.execute(
            select(Agent.id, Agent.name).where(
                Agent.id.in_(agents), caller_visible_filter(Agent, viewer_id, viewer_groups)
            )
        )
        names.update({str(agent_id): name for agent_id, name in rows.all()})
    return names


async def gate_records(
    db: AsyncSession,
    case_id: str,
    history: list[dict[str, Any]],
    *,
    viewer_id: uuid.UUID,
    open_keys: set[str] | None = None,
) -> list[dict[str, Any]]:
    """The case's gate records for this viewer; ``answer`` of the waiting gate events is extended in place.

    *open_keys* is ``open_gates.open_gate_item_keys`` when the caller read it already (#3164).
    """
    items = await _gate_items(case_id, viewer_id)
    by_id = {i["id"]: i for i in items if _uuid(i.get("id"))}
    decisions: list[dict[str, Any]] = []
    if by_id:
        rows = (
            await db.execute(
                select(Decision).where(
                    Decision.source_type == "work_item",
                    Decision.source_id.in_([_uuid(i) for i in by_id]),
                )
            )
        ).scalars()
        for decision in rows:
            item = by_id.get(str(decision.source_id)) or {}
            decisions.append(
                {
                    "gate": item.get("_gate"),
                    "work_item_id": item.get("id"),
                    "created_by_agent_id": item.get("created_by_agent_id"),
                    "decision": _row(decision),
                }
            )
    ids: dict[str, set[str]] = {"user": set(), "group": set(), "agent": set()}
    for entry in decisions:
        row = entry["decision"]
        if row.get("answered_by"):
            ids["user"].add(row["answered_by"])
        kind, _, ident = (row.get("recipient") or "").partition(":")
        if kind in ("user", "group") and ident:
            ids[kind].add(ident)
        if entry.get("created_by_agent_id"):
            ids["agent"].add(entry["created_by_agent_id"])
    for event in history:
        if event.get("kind") == "gate" and event.get("to") == "answered" and event.get("reason"):
            ids["user"].add(event["reason"])
        if event.get("kind") == "gate" and event.get("actor_type") == "agent" and event.get("actor"):
            ids["agent"].add(event["actor"])
    names = await _names(db, ids, viewer_id)
    from app.services.ctem.cases import open_gates
    from app.services.ctem.cases.case_audit import GATE_PHASE
    from app.services.ctem.decisions import gate_order as ctem_gate_order

    # Whether each gate's decision exists at all, whoever may read it (#1954): keys only, never content.
    if open_keys is None:
        open_keys = await open_gates.open_gate_item_keys(db, case_id)
    filed = {gate: ctem_gate_order.waited_refusal(gate, case_id, open_keys) is None for gate in GATE_PHASE}
    # The open decision of each gate (#4643): the record resolves to it, as get_ctem_case.pending_decisions reads it.
    records = gates.resolve(history, decisions, names=names, filed=filed, open_items=gates.open_gate_items(items))
    gates.attach(history, records)
    return records


async def other_decisions(
    db: AsyncSession, case_id: str, *, viewer_id: uuid.UUID, open_keys: set[str] | None = None
) -> list[dict[str, Any]]:
    """The open decisions of the case keyed outside the gate catalog that this viewer may read (#2782).

    The keys come from ``open_gates.open_gate_item_keys`` (whoever reads them; *open_keys*
    when the caller read it already, #3164); each item is then read with the viewer's own
    work-item visibility, so a decision the viewer may not read is never served.
    """
    from app.services.ctem.cases import open_gates

    if open_keys is None:
        open_keys = await open_gates.open_gate_item_keys(db, case_id)
    keys = sorted(k for k in open_keys if gates.other_key(k, case_id))
    by_key = await _items_by_key(case_id, set(keys), viewer_id, open_only=True)
    items = [i for key in keys for i in by_key.get(key, []) if i.get("needs_human")]
    if not items:
        return []
    rows: dict[str, dict[str, Any]] = {}
    for decision in (
        await db.execute(
            select(Decision).where(
                Decision.source_type == "work_item",
                Decision.source_id.in_([u for u in (_uuid(i.get("id")) for i in items) if u]),
            )
        )
    ).scalars():
        row = _row(decision)
        kept = rows.get(str(decision.source_id))
        # The newest decision row of an item wins (an item asked again opens a new one).
        if kept is None or str(row.get("created_at") or "") >= str(kept.get("created_at") or ""):
            rows[str(decision.source_id)] = row
    ids: dict[str, set[str]] = {"user": set(), "group": set(), "agent": set()}
    for item in items:
        if item.get("created_by_agent_id"):
            ids["agent"].add(str(item["created_by_agent_id"]))
    for row in rows.values():
        kind, _, ident = (row.get("recipient") or "").partition(":")
        if kind in ("user", "group") and ident:
            ids[kind].add(ident)
    names = await _names(db, ids, viewer_id)
    return gates.resolve_others(items, rows, case_id=case_id, names=names)
