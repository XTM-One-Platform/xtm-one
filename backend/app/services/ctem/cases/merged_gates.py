# SPDX-License-Identifier: Apache-2.0

"""The gates a merged case was waiting on, once its history is the survivor's (#7441).

A merge moves the history of the merged case to the survivor and cancels its decision cards. A ``waited`` gate left in
that history would make the survivor wait on a decision nobody can answer, and hold back the next ask of the same gate.
So the merge ends each wait whose card ended with it, as ``cancelled``, never as an answer:

- the wait is paired by its decision item, not by its gate: the survivor's own wait on the same gate stays open;
- a wait whose card is still open is kept: an item a run holds stays with that run, a card handed to the survivor
  serves it. ``gate_answer`` ends or answers it on the survivor when that item ends or is answered;
- a survivor a gate parked in ``waiting_decision`` that is left with no open decision goes back to ``analyzing``, and
  its loop is asked again.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import String, and_, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_status, evidence_requests, gate_answers, gate_pairs, open_gates
from app.services.ctem.cases.gate_keys import GATE_ITEM_PREFIXES
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.scoping import commit_events, loop_requests

#: How long before its card is filed, or after its wait is written, the other half may still be on its way.
FILING_GRACE = timedelta(minutes=15)

#: The gate a PIR desk draft card may carry with no ``ctem:`` card of its own.
REVIEW_GATE = "ctem.analyst_review"

#: The reason of the move ``case_status.after_gate`` writes when a gate parks a case.
_PARKED_BY_GATE = re.compile(r" at gate ctem\.[\w.]+$")

#: Why a survivor leaves ``waiting_decision`` after a merge, as its History says it.
HANDED_BACK = "no decision is open on this case after the merge: its next step is decided again"

#: What the reads below need of a history.
_KINDS = ("gate", "state", "evidence_request", loop_requests.LOOP_REQUESTED)


@dataclass
class Brought:
    """The histories of a merge, read before the merged ones move."""

    #: The survivor's own events.
    own: list[CtemCaseEvent] = field(default_factory=list)
    #: The open waits of each merged case.
    waits: dict[uuid.UUID, list[CtemCaseEvent]] = field(default_factory=dict)


async def read(db: AsyncSession, target_id: uuid.UUID, source_ids: Iterable[uuid.UUID]) -> Brought:
    """What the survivor and the merged cases waited on, before the merge."""
    rows = await db.execute(
        select(CtemCaseEvent)
        .where(CtemCaseEvent.case_id.in_([target_id, *source_ids]), CtemCaseEvent.kind.in_(_KINDS))
        .order_by(CtemCaseEvent.at.asc())
    )
    by_case: dict[uuid.UUID, list[CtemCaseEvent]] = {}
    for row in rows.scalars():
        by_case.setdefault(row.case_id, []).append(row)
    own = by_case.pop(target_id, [])
    waits = {case_id: found for case_id, events in by_case.items() if (found := gate_pairs.open_waits(events))}
    return Brought(own=own, waits=waits)


@dataclass(frozen=True)
class Card:
    """One decision item of a case, as the pairing reads it."""

    id: str
    key: str
    status: str
    created_at: datetime | None
    completed_at: datetime | None
    result: str | None
    payload: Any

    @property
    def open(self) -> bool:
        from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES

        return self.status not in WORK_ITEM_TERMINAL_STATUSES

    @property
    def answered(self) -> bool:
        """Whether a person answered it: its wait ended with that answer, never with a cancellation."""
        return isinstance(self.payload, Mapping) and bool(self.payload.get("answer"))

    def carries(self, gate: str, case_id: str) -> bool:
        """Whether a wait of *gate* on *case_id* may rest on this card (``open_gates.waited_item_keys``)."""
        keys = open_gates.waited_item_keys(gate, case_id)
        return self.key in keys if keys else self.key.startswith("ctem:") and self.key.endswith(case_id)

    def covers(self, wait: CtemCaseEvent) -> bool:
        """Whether *wait* was written while this card waited."""
        at, filed, ended = gate_answers.utc(wait.at), self.created_at, self.completed_at
        if filed is None or at < gate_answers.utc(filed) - FILING_GRACE:
            return False
        return ended is None or at <= gate_answers.utc(ended)


async def cards_of(db: AsyncSession, case_ids: Iterable[object], item_ids: Iterable[str] = ()) -> list[Card]:
    """The decision items keyed on *case_ids*, and those named by *item_ids*, oldest first."""
    from app.models.work_item import WorkItem

    named = []
    for value in item_ids:
        try:
            named.append(uuid.UUID(value))
        except ValueError:
            continue
    clauses = [WorkItem.correlation_key.like(f"ctem:%{case_id}") for case_id in case_ids]
    if named:
        clauses.append(WorkItem.id.in_(named))
    if not clauses:
        return []
    rows = await db.execute(
        select(
            WorkItem.id,
            WorkItem.correlation_key,
            WorkItem.status,
            WorkItem.created_at,
            WorkItem.completed_at,
            WorkItem.result,
            WorkItem.payload,
        )
        .where(or_(*clauses))
        .order_by(WorkItem.created_at.asc())
    )
    return [
        Card(str(i), str(key or ""), status, made, ended, result, payload)
        for i, key, status, made, ended, result, payload in rows.all()
    ]


async def open_decision(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether a decision of the case is open: a card waiting for a person, or a gate item a run works."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    text = str(case_id)
    keys = [key for gate in GATE_ITEM_PREFIXES for key in open_gates.waited_item_keys(gate, text)]
    found = await db.execute(
        select(WorkItem.id)
        .where(
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            or_(
                WorkItem.correlation_key.in_(keys),
                and_(
                    WorkItem.needs_human.is_(True),
                    or_(WorkItem.correlation_key.contains(text), cast(WorkItem.payload, String).contains(text)),
                ),
            ),
        )
        .limit(1)
    )
    return found.first() is not None


async def draft_card_open(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether a PIR desk draft card waiting for a person names the case: a review may wait on it."""
    from app.agents.opencti_pir_desk import DRAFT_APPROVAL_PREFIX
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    found = await db.execute(
        select(WorkItem.id)
        .where(
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            WorkItem.needs_human.is_(True),
            WorkItem.correlation_key.like(f"{DRAFT_APPROVAL_PREFIX}%"),
            cast(WorkItem.payload, String).contains(str(case_id)),
        )
        .limit(1)
    )
    return found.first() is not None


async def end_merged_waits(db: AsyncSession, target: CtemCase, brought: Brought, *, now: datetime) -> int:
    """End the waits the merge brought to *target* whose card ended with it; how many. The caller commits.

    Called once the merged cases' history is on *target* and their work is cancelled.
    """
    if not brought.waits or target.demo:
        return 0
    named = {str(w.work_item_id) for waits in brought.waits.values() for w in waits if w.work_item_id}
    cards = await cards_of(db, brought.waits, named)
    by_id = {card.id: card for card in cards}
    kept: list[CtemCaseEvent] = []
    ended: dict[tuple[str, str], list[CtemCaseEvent]] = {}
    cardless: list[CtemCaseEvent] = []
    for case_id, waits in brought.waits.items():
        for wait in waits:
            gate = str(wait.from_value or "")
            if wait.work_item_id:
                card = by_id.get(str(wait.work_item_id))
            else:
                own = [c for c in cards if c.carries(gate, str(case_id))]
                card = next((c for c in reversed(own) if c.open), own[-1] if own else None)
            if card is not None and card.open:
                # A run holds it, or it serves the survivor now: its own end or answer is written then.
                wait.work_item_id = card.id
                if card.carries(gate, str(case_id)):
                    # Still the merged case's own card: its end is told apart from the survivor's (``gate_pairs``).
                    wait.evidence = gate_answers.CASE_MERGED
                kept.append(wait)
            elif card is not None or wait.work_item_id:
                ended.setdefault((gate, card.id if card is not None else str(wait.work_item_id)), []).append(wait)
            elif gate == REVIEW_GATE and await draft_card_open(db, target.id):
                kept.append(wait)
            else:
                cardless.append(wait)
    count = 0
    for (_gate, card_id), waits in ended.items():
        db.add(gate_answers.end_waits(target, waits, now, evidence=gate_answers.CASE_MERGED, work_item_id=card_id))
        count += len(waits)
    # A wait that never had a card names nothing to end it by: the end of its gate would take another open wait too.
    others = {w.from_value for w in [*kept, *gate_pairs.open_waits(brought.own)]}
    unread = {id(w) for w in gate_pairs.open_waits([*brought.own, *cardless])}
    alone = [w for w in cardless if w.from_value not in others and id(w) in unread]
    for key in dict.fromkeys(w.from_value for w in alone):
        of_gate = [w for w in alone if w.from_value == key]
        db.add(gate_answers.end_waits(target, of_gate, now, evidence=gate_answers.CASE_MERGED))
        count += len(of_gate)
    if count and not kept and await hand_back(db, target, brought.own, now=now):
        ask_loop(db, target, brought.own, now=now)
    return count


def ask_loop(db: AsyncSession, case: CtemCase, history: list[Any], *, now: datetime) -> bool:
    """Ask the loop of a case handed back again; its event is raised once the caller commits."""
    return loop_requests.request_loop(
        db, commit_events.on_commit(db), case, actor=SYSTEM_ACTOR, reason=HANDED_BACK, history=history, now=now
    )


async def hand_back(db: AsyncSession, case: CtemCase, history: list[Any], *, now: datetime) -> bool:
    """Move *case* from ``waiting_decision`` to ``analyzing`` when no decision of it is open; whether it moved.

    Only a case a gate parked: one a person moved there by hand, or one that waits on evidence, is left as it is. So is
    one with a wait of its own whose card is not found: a review may wait on the analyst's mark with no card. *history*:
    the events of the case (gates, states, evidence requests).
    """
    if case.state != "waiting_decision" or case.demo:
        return False
    parks = [e for e in history if e.kind == "state" and e.to_value == "waiting_decision"]
    newest = max(parks, key=lambda e: gate_answers.utc(e.at)) if parks else None
    if newest is None or not _PARKED_BY_GATE.search(str(newest.reason or "")):
        return False
    if evidence_requests.person_evidence_requests(sorted(history, key=lambda e: gate_answers.utc(e.at))):
        return False
    if await open_decision(db, case.id):
        return False
    left = gate_pairs.open_waits(history)
    cards = await cards_of(db, [case.id]) if left else []
    ended: dict[tuple[str, str], list[Any]] = {}
    for wait in left:
        gate, named = str(wait.from_value or ""), str(wait.work_item_id or "")
        own = [c for c in cards if (c.id == named if named else c.carries(gate, str(case.id)) and c.covers(wait))]
        if not own or own[-1].answered:
            return False
        ended.setdefault((gate, own[-1].id), []).append(wait)
    for (_gate, card_id), waits in ended.items():
        why = gate_answers.DECISION_WITHDRAWN
        db.add(gate_answers.end_waits(case, waits, now, evidence=why, work_item_id=card_id))
    moved = case_status.move(case, "analyzing", now, actor=SYSTEM_ACTOR, reason=HANDED_BACK)
    if moved is not None:
        db.add(moved)
    return moved is not None


def end_card_waits(
    db: AsyncSession,
    case: CtemCase,
    item: Any,
    history: list[Any],
    *,
    now: datetime,
    evidence: str,
    named_only: bool = False,
) -> bool:
    """End the waits of *history* that rest on the decision *item*, which just ended; whether one was.

    A wait that names no item rests on the card of its gate, except with *named_only* (the card of a merged case: the
    merge named its waits). The event is added to *history* too, so what reads it next sees the wait ended.
    """
    found = gate_answers.gate_key(getattr(item, "correlation_key", None))
    if found is None:
        return False
    item_id = str(item.id)
    mine = (item_id,) if named_only else (None, "", item_id)
    waits = [w for w in gate_pairs.open_waits(history) if w.from_value == found[0] and w.work_item_id in mine]
    if not waits:
        return False
    row = gate_answers.end_waits(case, waits, now, evidence=evidence, work_item_id=item_id)
    db.add(row)
    history.append(row)
    return True


def merged_ids(events: Iterable[Any]) -> list[str]:
    """The ids of the cases a history says were merged into it."""
    return list(dict.fromkeys(str(e.from_value) for e in events if e.kind == "merge" and e.from_value))


def _asks(waits: list[Any]) -> int:
    """How many times a gate was asked: two waits written close to one another are one ask (#4839)."""
    count, last = 0, None
    for wait in waits:
        at = gate_answers.utc(wait.at)
        if last is None or at - last > FILING_GRACE:
            count += 1
        last = at
    return count


@dataclass(frozen=True)
class Orphans:
    """Waits left open on a card that ended."""

    gate: str
    card: Card
    waits: list[Any]
    evidence: str


def orphan_waits(events: list[Any], cards: list[Card], case_id: object, superseded: str) -> list[Orphans]:
    """The waits of a history a merge or a fold left with no card, read from what is stored (pure).

    A wait is one only when its card is found and ended: a card of a case merged into this one, or a card of this case a
    fold superseded (its result is *superseded*). Left as they are: a gate with an open card on this case or a merged
    one, a card a person answered, a wait with no such card, and a gate asked more often than cards are found for it:
    one of those waits may wait on purpose with no card.
    """
    survivor, merged = str(case_id), merged_ids(events)
    by_gate: dict[str, list[Any]] = {}
    for wait in gate_pairs.open_waits(events):
        by_gate.setdefault(str(wait.from_value or ""), []).append(wait)
    out: list[Orphans] = []
    for gate, waits in by_gate.items():
        of_gate = [c for c in cards if any(c.carries(gate, i) for i in (survivor, *merged))]
        if any(c.open for c in of_gate):
            continue
        ended = [
            c for c in of_gate if not c.answered and (c.result == superseded or any(c.carries(gate, i) for i in merged))
        ]
        found: dict[str, Orphans] = {}
        for wait in waits:
            named = str(wait.work_item_id or "")
            card = next((c for c in reversed(ended) if (c.id == named if named else c.covers(wait))), None)
            if card is not None:
                own = card.result == superseded
                why = gate_answers.DECISION_WITHDRAWN if own else gate_answers.CASE_MERGED
                found.setdefault(card.id, Orphans(gate, card, [], why)).waits.append(wait)
        unnamed = [w for w in waits if not w.work_item_id]
        if _asks(unnamed) > len(ended):
            out += [
                Orphans(o.gate, o.card, kept, o.evidence)
                for o in found.values()
                if (kept := [w for w in o.waits if w.work_item_id])
            ]
        else:
            out += found.values()
    return out


__all__ = [
    "REVIEW_GATE",
    "Brought",
    "Card",
    "Orphans",
    "ask_loop",
    "cards_of",
    "draft_card_open",
    "end_card_waits",
    "end_merged_waits",
    "hand_back",
    "merged_ids",
    "open_decision",
    "orphan_waits",
    "read",
]
