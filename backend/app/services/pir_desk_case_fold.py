# SPDX-License-Identifier: Apache-2.0

"""Every waiting PIR desk card lands in its CTEM case, once per version at boot (#4968, slice 2).

Before #4968 the PIR desk filed its draft validation cards
(``opencti:pir-desk:approval:draft:<draft>``) and its hunt hit cards
(``opencti:pir-desk:followup:hits:<rule>``) with no case: their keys name a draft or a rule,
never a case, so the #4388 fold (``work_item_case_decision_fold``) never saw them. Slice 1 makes
the desk record each top threat's hunt package as a signal keyed on the entity's OpenCTI id, so
the scope gate opens or joins one case per OpenCTI id (#4953).

This repair ends the loose cards filed before it, whatever wrote them, never by answering one:

* :func:`case_of_card`: the case a card belongs to, through the OpenCTI signals of the desk that
  name the card's subject (the draft, the rule or the entity id of its key) and have a case. One
  case per OpenCTI id: the oldest case the subject's signals joined wins.
* An open case: the card names it as ``payload.ctem_case_id`` (``work_item_ctem_case``), so every
  case view and the #4388 fold see it; when the case already has an open decision for the same
  person, the card's text is a note on that decision and the card is cancelled by the platform,
  citing the case and the decision.
* A case resolved ``not_relevant``: a draft card is cancelled by the platform citing the case (no
  second track); a hits card carries a fact the case did not read, so it is linked and kept, and
  the case gets a note naming it for a relevance pass by a person.
* Any other closed case: the card is linked and kept, a note on the case naming it.
* No case yet, but a desk hunt signal on the subject parked with no case (recorded before the
  gate knew the desk, slice 3): it is decided again and opens or joins its case
  (:func:`open_parked_hunt_case`), then the card is handled as above.
* No case found (no signal recorded yet, case opening paused or out of scope): the card is left
  as it is and counted ``unresolved``; the version marker is written only when none is left, so
  the next boot folds it once its case exists.

No OpenCTI draft is applied and no card is answered: every end is a platform cancel
(``work_item_case_decision_fold.platform_cancel``) naming the case.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Text, cast, select, text

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair runs again when this changes.
UPGRADE_REPAIR_VERSION = "4968.3"
#: Redis marker of a full pass (nothing left unresolved).
UPGRADE_MARKER_KEY = f"ctem:pir-desk-case-fold:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-pir-desk-case-fold"

#: Namespace of the desk's work items (``opencti_pir_desk.KEY_PREFIX``).
DESK_KEY_PREFIX = "opencti:pir-desk:"
#: The desk keys that are decisions about a draft, a rule or an entity (``opencti_pir_desk``).
DRAFT_PREFIX = f"{DESK_KEY_PREFIX}approval:draft:"
HITS_PREFIX = f"{DESK_KEY_PREFIX}followup:hits:"
FOLLOWUP_PREFIX = f"{DESK_KEY_PREFIX}followup:"
#: Oldest first: the most specific prefix is tried first.
CARD_PREFIXES: tuple[str, ...] = (DRAFT_PREFIX, HITS_PREFIX, FOLLOWUP_PREFIX)
#: The payload field a card names its case by (``work_item_ctem_case.CASE_LINK_FIELD``).
CASE_LINK_FIELD = "ctem_case_id"
#: Payload marker of a card this repair already noted on a closed case.
NOTED_KEY = "_pir_desk_case_noted"
#: Shortest subject a card key may carry: a shorter one would match unrelated evidence.
_MIN_SUBJECT = 8

#: The counts of a pass, in report order.
COUNT_KEYS: tuple[str, ...] = (
    "opened",
    "folded",
    "linked",
    "cancelled_not_relevant",
    "kept_new_fact",
    "kept_closed",
    "unresolved",
)


@dataclass(frozen=True)
class Card:
    """What a desk key says: its kind and the OpenCTI id it is about."""

    kind: str
    subject: str


def card_of_key(key: object) -> Card | None:
    """The kind (``draft``, ``hits``, ``followup``) and subject of a desk decision key, else ``None`` (pure).

    The subject is the last segment of the key: the draft id, the rule id, or the entity id of a
    follow-up. The desk's shared state key and a key with no usable subject are no card.
    """
    if not isinstance(key, str):
        return None
    for prefix, kind in ((DRAFT_PREFIX, "draft"), (HITS_PREFIX, "hits"), (FOLLOWUP_PREFIX, "followup")):
        if key.startswith(prefix):
            subject = key[len(prefix) :].strip().rsplit(":", 1)[-1].strip()
            if len(subject) < _MIN_SUBJECT:
                return None
            return Card(kind, subject)
    return None


def linked_case(payload: object) -> uuid.UUID | None:
    """The case a card's payload already names (``ctem_case_id``), else ``None`` (pure)."""
    if not isinstance(payload, Mapping):
        return None
    value = payload.get(CASE_LINK_FIELD)
    if not value:
        return None
    try:
        return uuid.UUID(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return None


def with_case(payload: object, case_id: uuid.UUID) -> dict[str, Any]:
    """*payload* naming *case_id* as its case (pure)."""
    out = dict(payload) if isinstance(payload, Mapping) else {}
    out[CASE_LINK_FIELD] = str(case_id)
    return out


async def case_of_card(db: Any, organization_id: uuid.UUID | None, card: Card) -> Any | None:
    """The CTEM case of *card*: the oldest case an OpenCTI signal naming its subject joined, else ``None``.

    The subject is matched on the signal's OpenCTI id (``source_external_id``), its subject
    reference, or anywhere in its evidence (the draft and the rule a hunt package signal names).
    """
    from sqlalchemy import or_

    from app.models.ctem_case import CtemCase
    from app.models.ctem_signal import CtemSignal

    subject = card.subject
    query = (
        select(CtemCase)
        .join(CtemSignal, CtemSignal.case_id == CtemCase.id)
        .where(
            CtemSignal.source_provider == "opencti",
            or_(
                CtemSignal.source_external_id == subject,
                CtemSignal.subject_ref == subject,
                cast(CtemSignal.evidence, Text).contains(subject),
            ),
        )
        .order_by(CtemCase.created_at.asc())
        .limit(1)
    )
    if organization_id is not None:
        query = query.where(CtemSignal.organization_id == organization_id)
    return (await db.execute(query)).scalars().first()


async def open_parked_hunt_case(db: Any, organization_id: uuid.UUID | None, card: Card, now: datetime) -> Any | None:
    """The case a parked PIR desk hunt signal naming *card*'s subject opens or joins, else ``None`` (#4968 slice 3).

    A hunt signal recorded before the scope gate knew the desk (``pir-desk:hunt:<OpenCTI id>``)
    was parked ``to_validate`` with no case when its threat reached no asset. It is decided again
    (the gate opens a desk hunt on its OpenCTI id, reach unproven), then its case opened or joined
    through ``open_from_signal``, the single way in. Case opening paused: ``None``, the card waits.
    """
    from sqlalchemy import or_

    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services import ctem_scope_gate_store as gate_store
    from app.services.ctem_scope_gate import PIR_DESK_HUNT_PREFIX

    subject = card.subject
    query = (
        select(CtemSignal)
        .where(
            CtemSignal.source_provider == "opencti",
            CtemSignal.case_id.is_(None),
            CtemSignal.dedupe_key.like(f"{PIR_DESK_HUNT_PREFIX}%"),
            CtemSignal.state.in_(gate_store.GATED_STATES),
            or_(
                CtemSignal.source_external_id == subject,
                CtemSignal.subject_ref == subject,
                cast(CtemSignal.evidence, Text).contains(subject),
            ),
        )
        .order_by(CtemSignal.created_at.asc())
    )
    if organization_id is not None:
        query = query.where(CtemSignal.organization_id == organization_id)
    for signal in (await db.execute(query)).scalars().all():
        if gate_store.dismissed(signal):
            continue
        async with db.begin_nested():
            await gate_store.evaluate(db, signal, now=now, remote_reads=False)
            case = await loop.open_from_signal(db, signal, now=now)
        if case is not None:
            return case
    return None


def _case_note(db: Any, case: Any, card: Any, reason: str, now: datetime) -> None:
    from app.models.ctem_case import CtemCaseEvent

    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor="system",
            kind="note",
            at=now,
            issue=None,
            to_value=str(card.id),
            reason=f"{reason} ({card.correlation_key}): {card.title or ''}"[:1000],
        )
    )


async def fold_pir_desk_cards(db: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """One pass over the waiting PIR desk cards; the counts and the unresolved card ids. The caller commits.

    A card held by a run or carrying an answer (``fleet_health_cards.card_in_hand``) is left to it.
    Idempotent: a second pass changes nothing.
    """
    from app.models.ctem_case import OPEN_STATES
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services import work_item_case_decision_fold as fold
    from app.services.fleet_health_cards import card_in_hand
    from app.services.organizations import get_primary

    now = now or datetime.now(UTC)
    counts: dict[str, Any] = {name: 0 for name in COUNT_KEYS}
    unresolved: list[str] = []
    primary = await get_primary(db)
    organization_id = getattr(primary, "id", None)
    cards = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    WorkItem.correlation_key.like(f"{DESK_KEY_PREFIX}%"),
                    fold.waits_for_a_person_clause(),
                )
                .order_by(WorkItem.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    for item in cards:
        card = card_of_key(item.correlation_key)
        if card is None or card_in_hand(item):
            continue
        case = None
        known = linked_case(item.payload)
        if known is not None:
            from app.models.ctem_case import CtemCase

            case = await db.get(CtemCase, known)
        if case is None:
            case = await case_of_card(db, organization_id, card)
        if case is None:
            # Slice 3: a hunt signal the gate parked with no case opens or joins it now.
            case = await open_parked_hunt_case(db, organization_id, card, now)
            if case is not None:
                counts["opened"] += 1
        if case is None:
            counts["unresolved"] += 1
            unresolved.append(str(item.id))
            continue
        if case.state in OPEN_STATES:
            folded = await fold.fold_into_open_decision(
                db,
                key=item.correlation_key,
                payload=with_case(item.payload, case.id),
                title=item.title,
                description=item.description,
                person=fold.person_of(item),
                now=now,
            )
            if folded is not None:
                item.payload = with_case(item.payload, case.id)
                fold.platform_cancel(
                    item,
                    f"Cancelled at upgrade (#4968): this PIR desk card belongs to CTEM case {case.id}, which already "
                    f"has the open decision {folded.decision_id} for the same person; this card's question is a "
                    "note on it. No OpenCTI draft was applied.",
                    now,
                )
                counts["folded"] += 1
            elif known != case.id:
                item.payload = with_case(item.payload, case.id)
                fold.prepend_note(item, f"Linked to CTEM case {case.id} at upgrade (#4968).", now)
                counts["linked"] += 1
            continue
        noted = isinstance(item.payload, Mapping) and item.payload.get(NOTED_KEY) == str(case.id)
        if case.resolution_kind == "not_relevant" and card.kind == "draft":
            _case_note(db, case, item, "PIR desk card ended at upgrade, the case is not relevant (#4968)", now)
            item.payload = with_case(item.payload, case.id)
            fold.platform_cancel(
                item,
                f"Cancelled at upgrade (#4968): CTEM case {case.id} of this threat was closed not relevant; a second "
                "track on the same threat is not opened. A new fact on the threat reopens the case. No OpenCTI "
                "draft was applied.",
                now,
            )
            counts["cancelled_not_relevant"] += 1
            continue
        if noted:
            continue
        payload = with_case(item.payload, case.id)
        payload[NOTED_KEY] = str(case.id)
        item.payload = payload
        if case.resolution_kind == "not_relevant":
            _case_note(
                db, case, item, "Hunt hits after the not-relevant close: a new fact for a relevance pass (#4968)", now
            )
            fold.prepend_note(
                item,
                f"Linked to CTEM case {case.id} at upgrade (#4968): the case was closed not relevant before these "
                "hits; they are a new fact, so this card stays for a person and the case names it.",
                now,
            )
            counts["kept_new_fact"] += 1
        else:
            _case_note(db, case, item, "PIR desk card still waiting, linked at upgrade (#4968)", now)
            fold.prepend_note(item, f"Linked to CTEM case {case.id} (closed: {case.state}) at upgrade (#4968).", now)
            counts["kept_closed"] += 1
    counts["unresolved_ids"] = unresolved[:50]
    return counts


async def _upgrade_done() -> bool:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.get(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("PIR desk case fold: marker not read (%s)", format_exception_message(exc))
        return False


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("PIR desk case fold: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, Any]:
    """#4968: :func:`fold_pir_desk_cards` at boot until a pass leaves no card unresolved.

    One replica at a time (a session advisory lock). The marker is written only after a pass with
    nothing unresolved, so a card whose case does not exist yet is folded at a later boot. Never
    raises; answers the counts (the fold report, logged).
    """
    from app.core.database import async_session

    counts: dict[str, Any] = {}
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
                    counts = await fold_pir_desk_cards(db)
                    await db.commit()
                if not counts.get("unresolved"):
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("PIR desk case fold at upgrade (#4968): %s", counts)
    except Exception as exc:
        logger.error("PIR desk case fold at upgrade not run: %s", format_exception_message(exc))
    return counts


__all__ = [
    "CARD_PREFIXES",
    "CASE_LINK_FIELD",
    "COUNT_KEYS",
    "UPGRADE_MARKER_KEY",
    "UPGRADE_REPAIR_VERSION",
    "Card",
    "card_of_key",
    "case_of_card",
    "fold_pir_desk_cards",
    "linked_case",
    "open_parked_hunt_case",
    "run_upgrade_repair",
    "with_case",
]
