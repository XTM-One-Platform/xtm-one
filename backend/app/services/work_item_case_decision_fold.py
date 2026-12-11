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

"""One person, one open decision per CTEM case (#4388).

A case waiting on a person already carries its decision (``ctem:remediation:<case>``,
``ctem:validation:<case>``...). Beside it, two kinds of card asked nothing new and still
landed in "waiting for me":

* the fleet health ``past_due`` advisory about the case's loop item
  (``fleet-health:<fleet>:past_due:<item>``), overdue only because it waits on that very
  decision;
* a card an agent or an assignment files about the case for the same person (an SLA
  briefing, ``sla-brief:<case id>``).

The platform now folds them, whatever writes them:

* :func:`case_of_key`: the case a key names, directly (``work_item_ctem_case.case_id_of``),
  through the item a ``past_due`` card is about, or through a UUID of the key that is a case.
* :func:`waits_for_a_person` / :func:`unowned_dated_clause`: the one definition of a card that
  waits for a person, shared by the fold, the repair and ``work_item._waits_for_person_clause``
  (#4424): a ``needs_human`` card, or an open card with no owner agent and a ``due_at`` (it joins
  the person's queue once due).
* :func:`fold_into_open_decision` (``create_work_item``): a card that waits for a person and is
  not a ``ctem:`` gate, on a case that already has an open decision for the same person, is never
  created; its text lands as a note on that decision and the decision is answered with
  ``folded_into``. The ``ctem:`` gates are the case's own decisions: their grouping (#2451)
  decides them, never this fold.
* :func:`case_decision_waited_on` (``work_item_past_due``, ``fleet_health_signals``): an item
  whose every blocker is an open decision of one open case; its ``work_item.past_due`` carries
  ``waits_on_case_decision`` (the fleet listener leaves it out), the decision gets one note, and
  the weekly check lists no ``past_due`` finding for it.
* :func:`run_upgrade_repair`: once per :data:`UPGRADE_REPAIR_VERSION`, at boot, the cards filed
  before the fold are ended (:func:`repair_case_decisions`).

A cancel written here carries :data:`PLATFORM_CANCEL_KEY` in its payload: it is never a
person's cancel under #4312 (``ctem_case_loop.held_decision``, ``ctem_case_stall``).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: Payload key of a cancel the platform wrote: never a person's cancel (#4312).
PLATFORM_CANCEL_KEY = "_platform_cancel"
#: Payload key of a decision that already got the "loop item past due" note for a due date.
PAST_DUE_NOTED_KEY = "_case_loop_past_due_noted"
#: Payload key of a pre-#4326 SLA-framed decision whose framing was noted as indicative.
SLA_FRAMING_NOTED_KEY = "_sla_framing_noted"
#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
#: 4424: the unowned dated cards join the selection.
#: 4950: a card naming its case by ``payload.ctem_case_id`` (the detection desk's gap card) folds.
UPGRADE_REPAIR_VERSION = "4950"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:case-decision-fold:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-case-decision-fold"
#: The key prefix of a CTEM gate, the case's own decision.
CTEM_GATE_PREFIX = "ctem:"
#: The key prefix of a case's remediation decision.
REMEDIATION_PREFIX = "ctem:remediation:"
#: A UUID written in a correlation key.
_UUID_IN_KEY = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
#: The words of a decision an SLA breach re-filed before #4326.
_SLA_FRAMING = re.compile(r"\bSLA\b|missed deadline|deadline missed|overdue", re.IGNORECASE)
#: Text cap of a folded card's note.
NOTE_CAP = 1500
#: Payload key of a decision: the keys of the cards already folded into it, one note per key.
FOLDED_KEYS_KEY = "_folded_card_keys"
#: How many folded keys a decision remembers.
FOLDED_KEYS_CAP = 50


def _uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return None


def uuids_in_key(key: object) -> list[uuid.UUID]:
    """The UUIDs *key* holds, in order, each once."""
    if not isinstance(key, str):
        return []
    found: list[uuid.UUID] = []
    for raw in _UUID_IN_KEY.findall(key):
        value = uuid.UUID(raw)
        if value not in found:
            found.append(value)
    return found


def is_ctem_gate(key: object) -> bool:
    """Whether *key* is a CTEM gate key (the case's own decision, never folded)."""
    return isinstance(key, str) and key.startswith(CTEM_GATE_PREFIX)


def unowned_dated_clause(now: datetime | None = None) -> Any:
    """SQL: an open card no owner agent acts on, with a due date (#4424).

    Nobody but its person can act on it, so it waits for that person once due: with *now*, the
    cards already past due (``work_item._waits_for_person_clause``); without, every such card,
    due or not yet (the fold and the boot repair, which act before the due date).
    """
    from sqlalchemy import and_

    from app.models.work_item import WorkItem

    due = WorkItem.due_at.isnot(None) if now is None else WorkItem.due_at < now
    return and_(WorkItem.owner_agent_id.is_(None), WorkItem.status == "open", due)


def waits_for_a_person_clause() -> Any:
    """SQL twin of :func:`waits_for_a_person`: ``needs_human``, or :func:`unowned_dated_clause`."""
    from sqlalchemy import or_

    from app.models.work_item import WorkItem

    return or_(WorkItem.needs_human.is_(True), unowned_dated_clause())


def waits_for_a_person(*, needs_human: object, owner_agent_id: object, status: object, due_at: object) -> bool:
    """Whether a card waits (or will wait, once due) for its person (#4424).

    The two branches of ``work_item._waits_for_person_clause``: a ``needs_human`` card, or an
    ``open`` card with no owner agent and a ``due_at``. An agent-owned card without
    ``needs_human`` is its agent's work, never folded.
    """
    if needs_human:
        return True
    return owner_agent_id is None and status == "open" and due_at is not None


def person_of(item: Any) -> uuid.UUID | None:
    """The person an item waits for: its recipient, else its user (``WorkItem.waits_for_user_id``)."""
    return getattr(item, "waits_for_user_id", None) or getattr(item, "user_id", None)


def note_line(text_: str, now: datetime) -> str:
    """A platform note, stamped like ``work_item.stamped_note``."""
    from app.services.work_item import stamped_note

    return stamped_note(text_, now)


def prepend_note(item: Any, line: str, now: datetime) -> None:
    """Put *line* on top of *item*'s description, as an ``update_work_item`` note does."""
    stamped = note_line(line, now)
    item.description = f"{stamped}\n\n{item.description}" if item.description else stamped
    item.last_activity_at = now


async def case_of_key(db: Any, key: object, payload: object = None) -> uuid.UUID | None:
    """The CTEM case *key* names, ``None`` for any other item.

    In order: the key itself (``work_item_ctem_case.case_id_of``); a fleet health ``past_due``
    card, through the item it is about; else the first UUID of the key that is a case id
    (``sla-brief:<case id>``).
    """
    from app.models.ctem_case import CtemCase
    from app.models.work_item import WorkItem
    from app.services.fleet_health_cards import PAST_DUE_CARD_SEGMENT, is_past_due_card
    from app.services.work_item_ctem_case import case_id_of

    direct = case_id_of(key, payload)
    if direct is not None:
        return direct
    if not isinstance(key, str):
        return None
    if is_past_due_card(key):
        item_id = _uuid(key.rsplit(PAST_DUE_CARD_SEGMENT, 1)[-1])
        if item_id is not None:
            row = (
                await db.execute(select(WorkItem.correlation_key, WorkItem.payload).where(WorkItem.id == item_id))
            ).first()
            if row is not None:
                found = case_id_of(row[0], row[1])
                if found is not None:
                    return found
    ids = uuids_in_key(key)
    if not ids:
        return None
    known = set((await db.execute(select(CtemCase.id).where(CtemCase.id.in_(ids)))).scalars())
    return next((cid for cid in ids if cid in known), None)


async def open_case_decisions(db: Any, case_id: uuid.UUID) -> list[Any]:
    """The open ``needs_human`` gates of *case_id* (``ctem:<what>:<case id>``), oldest first."""
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services.work_item_ctem_case import case_id_of

    rows = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    WorkItem.needs_human.is_(True),
                    WorkItem.correlation_key.like(f"{CTEM_GATE_PREFIX}%{case_id}"),
                )
                .order_by(WorkItem.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    return [row for row in rows if case_id_of(row.correlation_key, row.payload) == case_id]


async def _case_is_open(db: Any, case_id: uuid.UUID) -> bool:
    from app.models.ctem_case import OPEN_STATES, CtemCase

    state = (await db.execute(select(CtemCase.state).where(CtemCase.id == case_id))).scalar_one_or_none()
    return state in OPEN_STATES


@dataclass(frozen=True)
class Fold:
    """The open decision a new card folds into, and the note it gets (``None``: already noted).

    ``title`` and ``status`` are read off the decision row itself, so the answer to the folded
    card names the decision whatever the caller can read (#4931).
    """

    decision_id: uuid.UUID
    note: str | None
    title: str | None = None
    status: str | None = None


def fold_note(title: str | None, description: str | None, key: str | None) -> str:
    """The note a folded card leaves on the open decision: what it would have asked, capped."""
    lead = f"Folded into this decision (#4388): a card about the same case for the same person ({key or 'no key'})"
    body = " ".join(part.strip() for part in (title or "", description or "") if part and part.strip())
    if len(body) > NOTE_CAP:
        body = f"{body[:NOTE_CAP].rstrip()}..."
    return f"{lead}: {body}" if body else f"{lead}."


async def fold_into_open_decision(
    db: Any,
    *,
    key: str | None,
    payload: object,
    title: str | None,
    description: str | None,
    person: uuid.UUID | None,
    now: datetime,
) -> Fold | None:
    """Fold a new card that waits for a person into the open decision of its case, ``None`` to create it.

    The caller checks :func:`waits_for_a_person`. Only a card that is not a ``ctem:`` gate, on an open case that already has an open decision
    for *person*. The decision gets the note in the caller's transaction; the caller commits.
    A card re-filed under a key already folded into the decision leaves no second note.
    """
    if not key or is_ctem_gate(key) or person is None:
        return None
    case_id = await case_of_key(db, key, payload)
    if case_id is None or not await _case_is_open(db, case_id):
        return None
    decision = next((row for row in await open_case_decisions(db, case_id) if person_of(row) == person), None)
    if decision is None:
        return None
    payload = dict(decision.payload or {})
    folded = [k for k in payload.get(FOLDED_KEYS_KEY) or [] if isinstance(k, str)]
    if key in folded:
        return Fold(decision.id, None, getattr(decision, "title", None), getattr(decision, "status", None))
    note = fold_note(title, description, key)
    prepend_note(decision, note, now)
    payload[FOLDED_KEYS_KEY] = [*folded, key][-FOLDED_KEYS_CAP:]
    decision.payload = payload
    return Fold(decision.id, note, getattr(decision, "title", None), getattr(decision, "status", None))


async def case_decision_waited_on(db: Any, item: Any) -> Any | None:
    """The open decision *item* waits on alone, else ``None``.

    Every blocker of *item* is an open ``needs_human`` gate of one open case (the case's loop
    item behind its decision): the decision is the case's only owed step, so the item's lateness
    asks nothing of its owner. An item with no blocker, a blocker that is no decision, or
    decisions of several cases, answers ``None``.
    """
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services.work_item_ctem_case import case_id_of

    blocker_ids = [b for b in (_uuid(v) for v in (getattr(item, "blocked_on", None) or [])) if b is not None]
    if not blocker_ids or getattr(item, "blocked_on_refs", None):
        return None
    rows = (await db.execute(select(WorkItem).where(WorkItem.id.in_(blocker_ids)))).scalars().all()
    if len(rows) != len(set(blocker_ids)):
        return None
    cases: set[uuid.UUID] = set()
    for row in rows:
        if row.status not in WORK_ITEM_OPEN_STATUSES or not row.needs_human or not is_ctem_gate(row.correlation_key):
            return None
        case_id = case_id_of(row.correlation_key, row.payload)
        if case_id is None:
            return None
        cases.add(case_id)
    if len(cases) != 1 or not await _case_is_open(db, next(iter(cases))):
        return None
    return min(rows, key=lambda r: r.created_at or datetime.now(UTC))


def past_due_note(item: Any, due_iso: str | None) -> str:
    """The note the waited-on decision gets when the case's loop item crosses its due date."""
    return (
        f"The case's loop item {item.id} is past its due date ({due_iso or 'unknown'}) because it waits on "
        "this decision (#4388); no other card is filed."
    )


def note_past_due_on_decision(decision: Any, item: Any, due_iso: str | None, now: datetime) -> bool:
    """One note per loop item and due date on *decision*; whether it was written."""
    payload = dict(decision.payload or {})
    noted = dict(payload.get(PAST_DUE_NOTED_KEY) or {})
    if noted.get(str(item.id)) == due_iso:
        return False
    noted[str(item.id)] = due_iso
    payload[PAST_DUE_NOTED_KEY] = noted
    decision.payload = payload
    prepend_note(decision, past_due_note(item, due_iso), now)
    return True


async def items_waiting_on_case_decision(db: Any, item_ids: Sequence[object]) -> set[uuid.UUID]:
    """The ids among *item_ids* whose every blocker is an open decision of one open case."""
    from app.models.work_item import WorkItem

    ids = [i for i in (_uuid(v) for v in item_ids) if i is not None]
    if not ids:
        return set()
    rows = (await db.execute(select(WorkItem).where(WorkItem.id.in_(ids), WorkItem.blocked_on.isnot(None)))).scalars()
    out: set[uuid.UUID] = set()
    for row in rows:
        if await case_decision_waited_on(db, row) is not None:
            out.add(row.id)
    return out


def platform_cancel(item: Any, result: str, now: datetime) -> None:
    """Cancel *item* as the platform: ``needs_human`` and ask cleared, never a person's cancel (#4312)."""
    payload = dict(item.payload or {})
    payload[PLATFORM_CANCEL_KEY] = UPGRADE_REPAIR_VERSION
    item.payload = payload
    item.status = "cancelled"
    item.needs_human = None
    item.ask = None
    item.result = result
    item.completed_at = now
    item.last_activity_at = now
    item.claimed_by_agent_id = None
    item.claimed_by_run_id = None
    item.claimed_at = None


def is_platform_cancel(payload: object) -> bool:
    """Whether a cancelled item's *payload* says the platform cancelled it (#4388)."""
    return isinstance(payload, Mapping) and payload.get(PLATFORM_CANCEL_KEY) is not None


def has_sla_framing(item: Any) -> bool:
    """Whether a decision's title or question frames it as an SLA breach (pre-#4326 re-file)."""
    ask = getattr(item, "ask", None)
    question = ask.get("question") if isinstance(ask, Mapping) else ""
    return bool(_SLA_FRAMING.search(f"{getattr(item, 'title', '') or ''} {question or ''}"))


def filed_by_breach(decision: Any, case: Any) -> bool:
    """Whether *decision* was filed at or after its case's SLA breach, the provenance the repair needs.

    The words of a title can say "overdue" for any reason; a decision the case had before its breach
    is never an SLA re-file, so the repair never touches it.
    """
    breached = getattr(case, "sla_breached_at", None)
    created = getattr(decision, "created_at", None)
    if breached is None or created is None:
        return False
    if breached.tzinfo is None:
        breached = breached.replace(tzinfo=UTC)
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return bool(created >= breached)


def active_ticket(tickets: Iterable[object] | None) -> Mapping[str, Any] | None:
    """The newest ticket of a case still in flight (``ctem_case_status.TICKET_ACTIVE``), else ``None``."""
    from app.services.ctem_case_status import TICKET_ACTIVE

    found: Mapping[str, Any] | None = None
    for ticket in tickets or ():
        if isinstance(ticket, Mapping) and str(ticket.get("status") or "open") in TICKET_ACTIVE:
            found = ticket
    return found


async def repair_case_decisions(db: Any, *, now: datetime | None = None) -> dict[str, int]:
    """End the cards filed before #4388 that the fold now prevents; the counts. The caller commits.

    * ``past_due``: an open fleet health ``past_due`` card whose item waits on an open decision
      of its case alone is cancelled, the decision noted.
    * ``folded``: an open card that waits for a person (:func:`waits_for_a_person_clause`:
      ``needs_human``, or unowned with a due date, #4424) and is not a ``ctem:`` gate, on an open
      case with an open decision for the same person, is cancelled, its text noted on the decision.
    * ``sla_ticket``: an open SLA-framed ``ctem:remediation:<case>`` decision on a case already
      ``remediating`` with a ticket in flight is cancelled, the ticket named.
    * ``sla_noted``: the same decision on a case still ``waiting_decision`` is kept and noted:
      the SLA is indicative (#4312).

    A held card (a run's, or answered) is left to its run. Idempotent.
    """
    from app.models.ctem_case import CtemCase
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services.fleet_health_cards import card_in_hand, is_past_due_card

    now = now or datetime.now(UTC)
    counts = {"past_due": 0, "folded": 0, "sla_ticket": 0, "sla_noted": 0}
    cards = (
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    waits_for_a_person_clause(),
                    WorkItem.correlation_key.isnot(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for card in cards:
        if card.status not in WORK_ITEM_OPEN_STATUSES or card_in_hand(card):
            continue
        key = card.correlation_key
        if is_past_due_card(key):
            item_id = _uuid(key.rsplit(":", 1)[-1])
            item = await db.get(WorkItem, item_id) if item_id else None
            decision = await case_decision_waited_on(db, item) if item is not None else None
            if item is not None and decision is not None:
                prepend_note(decision, past_due_note(item, item.due_at.isoformat() if item.due_at else None), now)
                platform_cancel(
                    card,
                    f"Cancelled at upgrade (#4388): its item waits on the open decision {decision.id} of the "
                    "same case alone; that decision is the only step owed.",
                    now,
                )
                counts["past_due"] += 1
                continue
        if is_ctem_gate(key):
            continue
        fold = await fold_into_open_decision(
            db,
            key=key,
            payload=card.payload,
            title=card.title,
            description=card.description,
            person=person_of(card),
            now=now,
        )
        if fold is not None:
            platform_cancel(
                card,
                f"Cancelled at upgrade (#4388, #4424): the case already has the open decision {fold.decision_id} for "
                "the same person; this card's text is a note on it.",
                now,
            )
            counts["folded"] += 1
    remediation = (
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    WorkItem.needs_human.is_(True),
                    WorkItem.correlation_key.like(f"{REMEDIATION_PREFIX}%"),
                )
            )
        )
        .scalars()
        .all()
    )
    for decision in remediation:
        if card_in_hand(decision) or not has_sla_framing(decision):
            continue
        case_id = _uuid(str(decision.correlation_key).rsplit(":", 1)[-1])
        case = await db.get(CtemCase, case_id) if case_id else None
        if case is None or not filed_by_breach(decision, case):
            continue
        ticket = active_ticket(case.tickets)
        if case.state == "remediating" and ticket is not None:
            platform_cancel(
                decision,
                f"Cancelled at upgrade (#4388): filed by an SLA breach before #4326; the case is remediating "
                f"with ticket {ticket.get('key') or 'in flight'}, so this decision asks nothing.",
                now,
            )
            counts["sla_ticket"] += 1
        elif case.state == "waiting_decision" and not (decision.payload or {}).get(SLA_FRAMING_NOTED_KEY):
            payload = dict(decision.payload or {})
            payload[SLA_FRAMING_NOTED_KEY] = UPGRADE_REPAIR_VERSION
            decision.payload = payload
            prepend_note(
                decision,
                "This decision was filed by an SLA breach before #4326. The SLA is indicative (#4312): it is "
                "not the reason to decide; the case's facts are.",
                now,
            )
            counts["sla_noted"] += 1
    return counts


async def _upgrade_done() -> bool:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.get(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM case decision fold repair: marker not read (%s)", format_exception_message(exc))
        return False


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM case decision fold repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#4388: :func:`repair_case_decisions` once per :data:`UPGRADE_REPAIR_VERSION`, at boot.

    One replica at a time (a session advisory lock); the marker is written after a full pass.
    Never raises; answers the counts.
    """
    from app.core.database import async_session

    counts: dict[str, int] = {}
    try:
        if await _upgrade_done():
            return counts
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return counts
            try:
                async with async_session() as db:
                    counts = await repair_case_decisions(db)
                    await db.commit()
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4388 case decision fold at upgrade: %s", counts)
    except Exception as exc:
        logger.error("CTEM case decision fold at upgrade not run: %s", format_exception_message(exc))
    return counts


__all__ = [
    "PLATFORM_CANCEL_KEY",
    "UPGRADE_REPAIR_VERSION",
    "Fold",
    "active_ticket",
    "case_decision_waited_on",
    "case_of_key",
    "fold_into_open_decision",
    "fold_note",
    "has_sla_framing",
    "is_ctem_gate",
    "is_platform_cancel",
    "items_waiting_on_case_decision",
    "note_past_due_on_decision",
    "open_case_decisions",
    "person_of",
    "platform_cancel",
    "repair_case_decisions",
    "run_upgrade_repair",
    "unowned_dated_clause",
    "uuids_in_key",
    "waits_for_a_person",
    "waits_for_a_person_clause",
]
