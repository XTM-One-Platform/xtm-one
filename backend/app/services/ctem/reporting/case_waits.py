# SPDX-License-Identifier: Apache-2.0

"""What an open CTEM case waits on now: one reading, on the server (#7226).

The Cases list, its Kanban, its "Waits on" filter and sort, the case page and ``get_ctem_case`` each had
their own condition, and the list's saw a decision only in ``waiting_decision``: a case remediating behind an
open card, a ticket or a running loop step read "-", as a lost one does. They all serve ``waits_on`` now::

    {"kind": ..., "facet": ..., "at": ISO date or None, ...}

First match wins, on an open case (a closed one waits on nothing, ``None``):

1. ``decision``: a gate or an open decision card, in any open state; ``by`` the person it names, else the
   case owner, ``gate`` the gate key when a gate is waited, ``at`` since when. A card whose answer is held
   (#7417) is no wait while an agent may settle it;
2. ``read``: an agent read (``evidence_read``), ``at`` its next try;
3. ``loop``: a loop run or a background task it spawned works the case, ``at`` since when;
4. ``check``: the armed loop reminder (``next_check``), ``at`` its due time;
5. ``ticket``: an open ticket, by its key; ``at`` the end of its follow-up window while it is ahead. A
   window, never an armed check: nothing is scheduled at that date;
6. ``stalled`` (``at`` since when), ``queued`` (its catch-up place) or ``spent`` (its asks are spent);
7. ``none``: no next step is known; ``unknown`` when that could not be read, never said as ``none``.

``facet`` is the value the list filters on: ``person``, ``agent``, ``time``, ``ticket`` or ``nobody``.

The reads are a fixed number of statements for a page of cases (:func:`read`), never one per case. A card is
counted without the viewer's visibility, as the stall sweep counts it: the row says that a decision is
waiting, never its title.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import or_, select

from app.models.ctem_case import OPEN_STATES
from app.services.ctem.cases import case_routing as routing
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.cases import open_gates
from app.services.ctem.decisions import execution_failure_cases
from app.services.ctem.decisions import gate_order as order
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticketing

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

DECISION = "decision"
READ = "read"
LOOP = "loop"
CHECK = "check"
TICKET = "ticket"
STALLED = "stalled"
QUEUED = "queued"
SPENT = "spent"
NONE = "none"
UNKNOWN = "unknown"

#: The value of the list's "Waits on" filter each kind answers; ``unknown`` answers none.
FACET_OF: dict[str, str | None] = {
    DECISION: "person",
    READ: "agent",
    LOOP: "agent",
    CHECK: "time",
    TICKET: "ticket",
    STALLED: "nobody",
    QUEUED: "agent",
    SPENT: "nobody",
    NONE: "nobody",
    UNKNOWN: None,
}

logger = logging.getLogger(__name__)


@dataclass
class WaitReads:
    """What the store says of a page of open cases, by case id."""

    #: The cases with an open decision card, and since when.
    cards: dict[str, datetime | None] = field(default_factory=dict)
    #: The cases whose only open cards hold an answer the case's agent settles (#7417).
    settled: set[str] = field(default_factory=set)
    #: The cases a loop run or its background task works, and since when.
    loops: dict[str, datetime] = field(default_factory=dict)
    #: The ticket behaviours of the organization, for the follow-up window.
    behaviors: Any = None
    #: The store did not answer: a case with nothing else to say is ``unknown``.
    unread: bool = False


def _iso(value: object) -> str | None:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    return value if isinstance(value, str) and value else None


def _open_ids(rows: Iterable[Mapping[str, Any]]) -> list[uuid.UUID]:
    found: list[uuid.UUID] = []
    for row in rows:
        try:
            if row.get("state") in OPEN_STATES:
                found.append(uuid.UUID(str(row.get("id"))))
        except ValueError:
            continue
    return found


async def _linked_cards(db: AsyncSession, wanted: set[str]) -> dict[str, datetime | None]:
    """The cases of *wanted* named by an open card whose key does not end in the case id (#5740).

    The families the case page lists (``gate_order.case_decisions``), each by its own rule: an execution
    fault, a detection gap card, a production change and a PIR desk hunt card, never a filing one (#5875).
    One statement, plus the bounded reads of ``DerivedBatch`` when a hunt card names no case.
    """
    from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX, REMEDIATION_PREFIX
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.work_item_ctem_case import DerivedBatch, derived_cases, payload_case_ids

    changes = (order.PRODUCTION_CHANGE_RULE_PREFIX, order.PRODUCTION_CHANGE_CONTROL_PREFIX)
    prefixes = (EXECUTION_FAILURE_PREFIX, REMEDIATION_PREFIX, order.PIR_DESK_PREFIX, *changes)
    columns = ("id", "correlation_key", "payload", "ask", "title", "description", "blocked_reason", "created_at")
    rows = await db.execute(
        select(*(getattr(WorkItem, name) for name in columns)).where(
            WorkItem.needs_human.is_(True),
            # The sweep holds a case on its hunt card until the card is closed (#5875), whatever its answer.
            or_(WorkItem.correlation_key.like(f"{order.PIR_DESK_PREFIX}%"), stall.person_is_asked()),
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            or_(*(WorkItem.correlation_key.like(f"{prefix}%") for prefix in prefixes)),
        )
    )
    items: list[dict[str, Any]] = [dict(zip(columns, row, strict=True)) for row in rows.all()]
    hunts = [
        item
        for item in items
        if str(item["correlation_key"]).startswith(order.PIR_DESK_PREFIX)
        and order.pir_card_scope(item["payload"], item["correlation_key"]) == open_gates.PIR_HUNT_SCOPE
    ]
    batch = DerivedBatch(hunts)
    found: dict[str, datetime | None] = {}
    for item in items:
        key, payload = str(item["correlation_key"]), item["payload"]
        named: set[str] = set()
        if key.startswith(EXECUTION_FAILURE_PREFIX):
            named = set(execution_failure_cases.failure_cases(key, payload))
        elif key.startswith(changes):
            named = order.rule_change_cases(payload)
        elif key.startswith(REMEDIATION_PREFIX):
            named = {str(payload.get("ctem_case_id") or "").strip()} if isinstance(payload, dict) else set()
        elif any(item is hunt for hunt in hunts):
            named = {str(case_id) for case_id in payload_case_ids(payload)}
            if not named:
                derived = await derived_cases(item, batch)
                named = {str(case_id) for case_id in derived.case_ids} if derived is not None else set()
        for case_id in named & wanted:
            _keep_oldest(found, case_id, item["created_at"])
    return found


async def _held_cards(db: AsyncSession, ids: list[uuid.UUID], cards: dict[str, datetime | None]) -> set[str]:
    """The cases of *ids* where only held answers are left (#7417); *cards* is corrected in place.

    A held answer owes the person nothing while an agent may run, so its card names nobody; with no agent it is
    the person's again (``work_item_held_answer``). A stale card nobody answered is still theirs.
    """
    from app.services.work_item_held_answer import held_answers_wait

    found = await stall.held_cards(db, ids)
    if not found:
        return set()
    waits = await held_answers_wait(db)
    settled: set[str] = set()
    for case_id, (asked, others) in found.items():
        if waits:
            _keep_oldest(cards, case_id, asked)
        elif not others:
            settled.add(case_id)
            cards.pop(case_id, None)
    return settled


def _keep_oldest(found: dict[str, datetime | None], case_id: str, asked: datetime | None) -> None:
    known = found.get(case_id)
    if known is None or (asked is not None and asked < known):
        found[case_id] = asked


async def read(
    db: AsyncSession,
    case_ids: Iterable[uuid.UUID],
    organization_id: object,
    *,
    now: datetime | None = None,
    own_session: bool = False,
) -> WaitReads:
    """The store's part of the reading for a page of open cases, in a fixed number of statements.

    In a savepoint and never raising: a failed read leaves the caller's transaction usable and the rows say
    what they know without it. *own_session*: nothing else is in *db*'s transaction, which a failed read rolls
    back whole, with no savepoint to send (#6303).
    """
    ids = list(case_ids)
    if not ids:
        return WaitReads()
    try:
        async with nullcontext() if own_session else db.begin_nested():
            cards = await stall.open_cards(db, ids)
            settled = await _held_cards(db, ids, cards)
            for case_id, asked in (await _linked_cards(db, {str(i) for i in ids})).items():
                _keep_oldest(cards, case_id, asked)
            loops = await stall.working_runs(db, ids, now)
            behaviors = None
            if isinstance(organization_id, uuid.UUID):
                behaviors = tb.of_rows(await tb.rows(db, organization_id))
    except Exception:
        logger.warning("CTEM cases: what they wait on could not be read", exc_info=True)
        if own_session:
            await db.rollback()
        return WaitReads(unread=True)
    return WaitReads(cards=cards, settled=settled, loops=loops, behaviors=behaviors)


def _decision(row: Mapping[str, Any], reads: WaitReads) -> dict[str, Any] | None:
    wait = row.get("waiting_on") or {}
    case_id = str(row.get("id"))
    # The status itself or a gate of the history. The cards the case page counted (`decisions`) answer only when
    # the store's own read failed: they hold one its person already answered with "keep waiting" (#7227).
    counted = reads.unread and bool(wait.get("decisions"))
    recorded = row.get("state") == "waiting_decision" or bool(wait.get("gate")) or counted
    # Every open evidence request is an agent's (#4849): no decision is owed for it.
    agent_reads = bool(row.get("evidence_read")) and row.get("state") != "waiting_decision"
    if case_id not in reads.cards and (not recorded or agent_reads or case_id in reads.settled):
        return None
    since = _iso(wait.get("since")) if recorded else None
    return {
        "kind": DECISION,
        "at": since or _iso(reads.cards.get(case_id)),
        "by": wait.get("by") or row.get("owner_user_id"),
        "gate": wait.get("gate") if recorded else None,
    }


def _ticket(row: Mapping[str, Any], reads: WaitReads, now: datetime) -> dict[str, Any] | None:
    if not isinstance(row.get("tickets"), list):
        return None
    follow = ticketing.ticket_follow_up(cast(Any, SimpleNamespace(tickets=row["tickets"])), reads.behaviors, now)
    if follow is None:
        return None
    first = min(follow["tickets"], key=lambda ticket: ticket["next_check_at"])
    return {"kind": TICKET, "at": None if first["stale"] else first["next_check_at"], "ticket": first["ticket"]}


def reading(row: Mapping[str, Any], reads: WaitReads, now: datetime) -> dict[str, Any] | None:
    """What one case row waits on, first match of the module's list; ``None`` on a closed case. Pure."""
    if row.get("state") not in OPEN_STATES:
        return None
    found = _decision(row, reads)
    evidence, check = row.get("evidence_read"), row.get("next_check")
    started = reads.loops.get(str(row.get("id")))
    if found is not None:
        pass
    elif evidence:
        found = {"kind": READ, "at": _iso(evidence.get("next_try_at"))}
    elif started is not None:
        found = {"kind": LOOP, "at": _iso(started)}
    elif check and check.get("due_at"):
        found = {"kind": CHECK, "at": _iso(check["due_at"])}
    else:
        found = _ticket(row, reads, now)
    if found is None:
        # The catch-up asks New cases only (#2811).
        new = row.get("state") == "new"
        if row.get("stalled_since"):
            found = {"kind": STALLED, "at": _iso(row["stalled_since"])}
        elif new and row.get("catch_up"):
            found = {"kind": QUEUED, "at": None}
        elif new and row.get("catch_up_spent"):
            found = {"kind": SPENT, "at": None}
        else:
            found = {"kind": UNKNOWN if reads.unread else NONE, "at": None}
    return {**found, "facet": FACET_OF[found["kind"]]}


async def with_waits(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    organization_id: object,
    *,
    now: datetime | None = None,
    catch_up_read: bool = False,
) -> None:
    """Add ``waits_on`` to each case row that has none yet, in place.

    The rows carry their position (``waiting_on``, ``evidence_read``, ``stalled_since``) and ``next_check``.
    *catch_up_read* false: the catch-up place is read here, for the New cases nothing else answers for.
    """
    asked = [row for row in rows if "waits_on" not in row]
    if not asked:
        return
    now = now or datetime.now(UTC)
    reads = await read(db, _open_ids(asked), organization_id, now=now)
    for row in asked:
        row["waits_on"] = reading(row, reads, now)
    if catch_up_read:
        return
    left = [r for r in asked if r.get("state") == "new" and (r["waits_on"] or {}).get("kind") in (NONE, UNKNOWN)]
    await routing.with_catch_up(db, left)
    for row in left:
        row["waits_on"] = reading(row, reads, now)
