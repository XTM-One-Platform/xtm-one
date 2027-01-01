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
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.decision import Decision
from app.services.ctem.cases import case_audit, gate_keys
from app.services.ctem.decisions import case_gate_records as gates
from app.services.ctem.decisions import gate_order as ctem_gate_order
from app.services.ctem.reporting.case_names import Names, Refs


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
#: The most items of one case each read below fetches.
CASE_ITEMS_MAX = 500


@dataclass(frozen=True)
class CaseCards:
    """The decision items of one case a viewer may read, and their ``decisions`` rows by item id."""

    #: The items of the gate catalog, each with its ``_gate``.
    gates: list[dict[str, Any]] = field(default_factory=list)
    #: The open items waiting for a person, keyed outside the catalog (#2782).
    others: list[dict[str, Any]] = field(default_factory=list)
    decisions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def _by_key(items: list[dict[str, Any]], keys: Iterable[str]) -> list[dict[str, Any]]:
    """The items of *keys*, in the order of the keys, at most :data:`PER_KEY` of each (pure)."""
    found: dict[str, list[dict[str, Any]]] = {key: [] for key in keys}
    for item in items:
        of_key = found.get(str(item.get("correlation_key")))
        if of_key is not None and len(of_key) < PER_KEY:
            of_key.append(item)
    return [item for of_key in found.values() for item in of_key]


async def read_cards(
    db: AsyncSession,
    case_id: str,
    *,
    viewer_id: uuid.UUID,
    open_keys: set[str],
    readable: list[uuid.UUID] | None = None,
) -> CaseCards:
    """The case's decision items this viewer may read, and their decisions (#6303).

    The viewer's items by their exact keys (#3164): the gate catalog's, whatever their status, then those of
    *open_keys* (``open_gates.open_gate_item_keys``: whoever reads them) keyed outside it, while they are open. Each
    read has its own limit, so the finished cards of the gates never hide an open card of another key; the second is
    sent only when such a key exists.
    Each item is read with the viewer's own work-item visibility, so a decision the viewer may not read is never
    served. *readable* is ``work_item.readable_workspaces_of`` of the viewer when the caller read it already.
    """
    from app.services import work_item as work_item_service

    gate_of = gate_keys.item_keys(case_id)
    other_keys = sorted(k for k in open_keys if gates.other_key(k, case_id) and k not in gate_of)
    items = await work_item_service.list_work_items(
        user_id=str(viewer_id),
        correlation_keys=sorted(gate_of),
        limit=CASE_ITEMS_MAX,
        readable_workspaces=readable,
    )
    still_open: list[dict[str, Any]] = []
    if other_keys:
        still_open = await work_item_service.list_work_items(
            user_id=str(viewer_id),
            correlation_keys=other_keys,
            open_only=True,
            limit=CASE_ITEMS_MAX,
            readable_workspaces=readable,
        )
    of_gates = [{**item, "_gate": gate_of[str(item["correlation_key"])]} for item in _by_key(items, gate_of)]
    others = [item for item in _by_key(still_open, other_keys) if item.get("needs_human")]
    ids = [ident for item in (*of_gates, *others) if (ident := _uuid(item.get("id")))]
    decisions: dict[str, list[dict[str, Any]]] = {}
    if ids:
        query = select(Decision).where(Decision.source_type == "work_item", Decision.source_id.in_(ids))
        for decision in (await db.execute(query)).scalars():
            decisions.setdefault(str(decision.source_id), []).append(_row(decision))
    return CaseCards(of_gates, others, decisions)


def refs(cards: CaseCards, history: list[dict[str, Any]]) -> Refs:
    """The ids the records of *cards* and of the gate events of *history* name (pure)."""
    found = Refs()
    for item in (*cards.gates, *cards.others):
        if item.get("created_by_agent_id"):
            found.agents.add(str(item["created_by_agent_id"]))
        for row in cards.decisions.get(str(item.get("id")), []):
            if row["answered_by"]:
                found.users.add(row["answered_by"])
            kind, _, ident = (row["recipient"] or "").partition(":")
            if kind in ("user", "group") and ident:
                (found.users if kind == "user" else found.groups).add(ident)
    for event in history:
        if event.get("kind") != "gate":
            continue
        if event.get("to") == "answered" and event.get("reason"):
            found.users.add(event["reason"])
        if event.get("actor_type") == "agent" and event.get("actor"):
            found.agents.add(event["actor"])
    return found


def _names(read: Names, wanted: Refs) -> dict[str, str]:
    """The names of *wanted* among those of the whole page (pure)."""
    people = {ident: name or read.emails[ident] for ident, name in read.people.items() if ident in wanted.users}
    teams = {ident: name for ident, name in read.teams.items() if ident in wanted.groups}
    return {**people, **teams, **{ident: name for ident, name in read.agents.items() if ident in wanted.agents}}


def gate_records(
    case_id: str, history: list[dict[str, Any]], cards: CaseCards, read: Names, open_keys: set[str]
) -> list[dict[str, Any]]:
    """The case's gate records for this viewer; ``answer`` of the waiting gate events is extended in place."""
    decisions = [
        {
            "gate": item.get("_gate"),
            "work_item_id": item.get("id"),
            "created_by_agent_id": item.get("created_by_agent_id"),
            "decision": row,
        }
        for item in cards.gates
        for row in cards.decisions.get(str(item.get("id")), [])
    ]
    # Whether each gate's decision exists at all, whoever may read it (#1954): keys only, never content.
    filed = {gate: ctem_gate_order.waited_refusal(gate, case_id, open_keys) is None for gate in case_audit.GATE_PHASE}
    # The open decision of each gate (#4643): the record resolves to it, as get_ctem_case.pending_decisions reads it.
    names = _names(read, refs(CaseCards(gates=cards.gates, decisions=cards.decisions), history))
    open_items = gates.open_gate_items(cards.gates)
    records = gates.resolve(history, decisions, names=names, filed=filed, open_items=open_items)
    gates.attach(history, records)
    return records


def other_decisions(case_id: str, cards: CaseCards, read: Names) -> list[dict[str, Any]]:
    """The open decisions of the case keyed outside the gate catalog that this viewer may read (#2782)."""
    if not cards.others:
        return []
    # The newest decision row of an item wins (an item asked again opens a new one).
    rows = {
        str(item["id"]): sorted(found, key=lambda row: str(row.get("created_at") or ""))[-1]
        for item in cards.others
        if (found := cards.decisions.get(str(item.get("id"))))
    }
    names = _names(read, refs(CaseCards(others=cards.others, decisions=cards.decisions), []))
    return gates.resolve_others(cards.others, rows, case_id=case_id, names=names)
