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

"""A fleet health ``past_due`` decision card follows the item it is about (#3820).

The fleet orchestrator files the owner's decision about an overdue member
item under ``fleet-health:<fleet id>:past_due:<item id>``: a new due date, a
new owner or a cancellation. The card is a snapshot. When the item gets a new
blocker, its blockers are all cancelled, its due date moves ahead or it is
finished, the card describes a state that no longer exists, and answering it
would act on the item against the decision now owed. The platform cancels
such cards itself, the result naming what changed:

* :func:`supersession_result` reads one write of the item (pure): the text
  of the cancellation, or ``None`` when the card still stands (the item
  still waits on the same blockers and is still past due).
* :func:`supersede_past_due_cards` cancels the open cards about an item,
  ``needs_human`` cleared, and raises their status events. Never raises: the
  item's own write already landed.

A card whose item still waits on the same blocker is left alone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import select

from app.core.utils import format_exception_message, safe_uuid
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WORK_ITEM_TERMINAL_STATUSES

logger = logging.getLogger(__name__)

#: The segment of a fleet health card's key that names the overdue item after it.
PAST_DUE_CARD_SEGMENT = ":past_due:"
#: The key prefix of the fleet health decision items (``services/fleets.py``).
FLEET_HEALTH_PREFIX = "fleet-health:"


def past_due_card_key_pattern(item_id: object) -> str:
    """The SQL ``LIKE`` pattern of the cards about *item_id*, whatever the fleet."""
    return f"{FLEET_HEALTH_PREFIX}%{PAST_DUE_CARD_SEGMENT}{item_id}"


def is_past_due_card_key(key: object, item_id: object) -> bool:
    """Whether *key* is a fleet health ``past_due`` card about *item_id*."""
    return (
        isinstance(key, str)
        and key.startswith(FLEET_HEALTH_PREFIX)
        and key.endswith(f"{PAST_DUE_CARD_SEGMENT}{item_id}")
    )


def is_past_due_card(key: object) -> bool:
    """Whether *key* is a fleet health ``past_due`` card about any item."""
    return isinstance(key, str) and key.startswith(FLEET_HEALTH_PREFIX) and PAST_DUE_CARD_SEGMENT in key


#: Days an answer may push a due date ahead by, at most.
MAX_DUE_DAYS = 365
#: ``+7 days`` / ``7 days`` in an option label or an answer text.
_DAYS = re.compile(r"\+?\s*(\d{1,3})\s*days?\b", re.IGNORECASE)
#: An ISO date, with an optional time, written in an answer text.
_ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2})?))?")


def _date_in(text: str) -> datetime | None:
    match = _ISO_DATE.search(text)
    if match is None:
        return None
    try:
        day = datetime.fromisoformat(match.group(1))
        clock = time.fromisoformat(match.group(2)) if match.group(2) else time(23, 59, 59)
    except ValueError:
        return None
    return datetime.combine(day.date(), clock, tzinfo=UTC)


def past_due_answer_due_at(label: str | None, text: str | None, *, answered_at: datetime) -> datetime | None:
    """The due date a ``past_due`` card's answer sets, or ``None`` when it names none (#4304).

    The option carries its value: ``New due date: +7 days`` is seven days after
    *answered_at*. A free text is read too: a number of days, or an ISO date
    (``2026-12-20``, the end of that day UTC, or ``2026-12-20 09:00``). A date
    that is not after *answered_at*, or more than :data:`MAX_DUE_DAYS` ahead,
    is no answer: the card goes back to its owner.
    """
    answered = _aware(answered_at) or datetime.now(UTC)
    for source in (label, text):
        if not source:
            continue
        due = _date_in(source)
        if due is None:
            days = _DAYS.search(source)
            due = answered + timedelta(days=int(days.group(1))) if days else None
        if due is not None:
            if answered < due <= answered + timedelta(days=MAX_DUE_DAYS):
                return due
            return None
    return None


#: The key of a ``past_due`` card's new due date option; ``due_date_7`` also carries its days.
DUE_DATE_OPTION = "due_date"


def past_due_answer_fields(
    key: object, label: str | None, text: str | None, *, option: object = None, answered_at: datetime
) -> dict[str, Any]:
    """The resolved value an answer to the ``past_due`` card *key* carries, stored on ``payload.answer`` (#4304).

    *option* is the key of the option chosen: :data:`DUE_DATE_OPTION`, alone or
    with its days, is the new due date one. ``due_at`` (ISO) when the answer
    names a date; ``missing`` (``"due date"``) when that option was chosen and no
    date can be read, so "Fleet health answered" puts the card back to its owner
    instead of completing it done. Empty for any other card or answer.

    The text is read for a date only under the new due date option, or when no
    option is chosen: a new owner or a cancellation whose text mentions days
    carries nothing. A card filed without these keys still carries the value its
    label writes (``New due date: +7 days``).
    """
    if not is_past_due_card(key):
        return {}
    chosen, _, days = str(option or "").strip().casefold().partition(f"{DUE_DATE_OPTION}_")
    asks_date = chosen == DUE_DATE_OPTION or (not chosen and bool(days))
    if asks_date and days.isdigit():
        label = f"+{int(days)} days"
    due = past_due_answer_due_at(label, text if asks_date or not label else None, answered_at=answered_at)
    if due is not None:
        return {"due_at": due.isoformat()}
    return {"missing": "due date"} if asks_date else {}


def _ids(values: Iterable[object] | None) -> list[str]:
    return sorted({str(v) for v in values or () if v})


def _ref_label(ref: Mapping[str, Any]) -> str:
    kind = str(ref.get("kind") or "reference")
    repo = ref.get("repo")
    number = ref.get("number")
    if repo and number is not None:
        return f"{kind} {repo}#{number}"
    for field in ("task", "workflow", "pattern", "carries", "sha"):
        if ref.get(field):
            return f"{kind} {ref[field]}"
    return kind


def _refs_signature(refs: Sequence[object] | None) -> list[str]:
    return sorted(json.dumps(r, sort_keys=True, default=str) for r in refs or () if r)


def blockers_changed(
    blocked_on_before: Sequence[object] | None,
    refs_before: Sequence[object] | None,
    blocked_on_after: Sequence[object] | None,
    refs_after: Sequence[object] | None,
) -> bool:
    """Whether the item waits on other items or references than before (order ignored)."""
    return _ids(blocked_on_before) != _ids(blocked_on_after) or _refs_signature(refs_before) != _refs_signature(
        refs_after
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def supersession_result(
    item: Any,
    *,
    previous_status: str | None,
    blocked_on_before: Sequence[object] | None,
    refs_before: Sequence[object] | None,
    blockers_written: bool,
    due_before: datetime | None,
    now: datetime,
) -> str | None:
    """The result of the cards about *item* after one write of it, or ``None`` when they stand.

    *blockers_written* says the write set ``blocked_on`` or ``blocked_on_refs``;
    a status change alone (a claim clearing the references of a blocked item)
    is not a new blocker.
    """
    if due_before is None and getattr(item, "due_at", None) is None:
        # Never had a due date: no past_due card can be about it.
        return None
    status = getattr(item, "status", None)
    if status in WORK_ITEM_TERMINAL_STATUSES:
        if previous_status in WORK_ITEM_TERMINAL_STATUSES:
            return None
        return f"Superseded: the item is {status}."
    blocked_on_after = getattr(item, "blocked_on", None)
    refs_after = getattr(item, "blocked_on_refs", None)
    if blockers_written and blockers_changed(blocked_on_before, refs_before, blocked_on_after, refs_after):
        waits = _ids(blocked_on_after) + [_ref_label(r) for r in refs_after or () if isinstance(r, Mapping)]
        if waits:
            return f"Superseded: the item now waits on {', '.join(waits)}."
        return "Superseded: the item no longer waits on the blocker this card was about."
    due_after = _aware(getattr(item, "due_at", None))
    if due_after is not None and due_after != _aware(due_before) and due_after > now:
        return f"Superseded: the item's due date moved to {due_after.isoformat()}."
    return None


def card_in_hand(card: Any) -> bool:
    """Whether *card* is being acted on, so a sweep must leave it alone.

    A card holding its owner's answer (``payload.answer``) or claimed by a run
    is the one the "Fleet health answered" listener is applying: its own write
    of the item (a new due date, a cancellation) must not cancel it.
    """
    payload = getattr(card, "payload", None)
    if isinstance(payload, Mapping) and payload.get("answer"):
        return True
    return getattr(card, "claimed_by_run_id", None) is not None


def lost_blockers_result(blockers: Sequence[object]) -> str:
    """The result of the cards about an item whose blockers were all cancelled or are gone."""
    return f"Superseded: every item it was blocked on is cancelled or gone ({', '.join(_ids(blockers))})."


async def supersede_past_due_cards(item_id: object, result: str) -> list[uuid.UUID]:
    """Cancel the open ``fleet-health:*:past_due:<item_id>`` cards with *result*; their ids.

    Each card is cancelled with ``needs_human`` and its ask cleared, so its
    decision leaves the bell, and its status event is raised after the
    commit. A card another write holds locked is left for the next write;
    a card in hand (answered, or claimed by a run) is left to its run.
    Never raises.
    """
    from app.core.database import async_session
    from app.models.work_item import WorkItem

    wid = safe_uuid(str(item_id)) if item_id else None
    if wid is None:
        return []
    now = datetime.now(UTC)
    previous: dict[uuid.UUID, str] = {}
    try:
        async with async_session() as db:
            cards = (
                (
                    await db.execute(
                        select(WorkItem)
                        .where(
                            WorkItem.correlation_key.like(past_due_card_key_pattern(wid)),
                            WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                        )
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            for card in cards:
                if not is_past_due_card_key(card.correlation_key, wid) or card_in_hand(card):
                    continue
                previous[card.id] = card.status
                card.status = "cancelled"
                card.needs_human = False
                card.ask = None
                card.result = result
                card.claimed_by_agent_id = None
                card.claimed_by_run_id = None
                card.claimed_at = None
                card.last_activity_at = now
            if previous:
                await db.commit()
    except Exception as exc:
        logger.warning("Fleet health cards about work item %s not superseded: %s", wid, format_exception_message(exc))
        return []
    from app.services.work_item import publish_transition

    for card_id, status in previous.items():
        await publish_transition(card_id, previous_status=status)
    return list(previous)


#: Most item ids one ``LIKE`` read of :func:`cancel_past_due_cards_about` names (#4383).
PAST_DUE_READ_BATCH = 100


def _cancel_card(card: Any, result: str, now: datetime) -> None:
    card.status = "cancelled"
    card.needs_human = False
    card.ask = None
    card.result = result
    card.completed_at = now
    card.claimed_by_agent_id = None
    card.claimed_by_run_id = None
    card.claimed_at = None
    card.last_activity_at = now


async def cancel_past_due_cards_about(
    db: Any, item_ids: Iterable[object], result: str, *, now: datetime, skip: Iterable[object] = ()
) -> dict[uuid.UUID, str]:
    """Cancel, on the caller's session, the open ``past_due`` cards about *item_ids*; ``{card id: previous status}`` (#4383).

    The bulk writer of an item (a CTEM case close cancelling its work) never goes
    through the work item service, so :func:`supersede_past_due_cards` never runs for
    it. This is its twin in the caller's transaction: each card is cancelled with
    *result*, ``needs_human`` and its ask cleared. A card in hand (answered, or claimed
    by a run) is left to its run; a card another write holds locked is left for it;
    the ids in *skip* (cards the caller already cancelled) are not read again. The
    caller commits, then raises the status events (:func:`publish_after_commit`).
    """
    from sqlalchemy import or_

    from app.models.work_item import WorkItem

    ids = sorted({str(wid) for wid in (safe_uuid(str(i)) for i in item_ids if i) if wid})
    skipped = {str(s) for s in skip if s}
    previous: dict[uuid.UUID, str] = {}
    for start in range(0, len(ids), PAST_DUE_READ_BATCH):
        chunk = ids[start : start + PAST_DUE_READ_BATCH]
        rows = await db.execute(
            select(WorkItem)
            .where(
                or_(*(WorkItem.correlation_key.like(past_due_card_key_pattern(i)) for i in chunk)),
                WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
            )
            .with_for_update(skip_locked=True)
        )
        for card in rows.scalars():
            key = getattr(card, "correlation_key", None)
            if not any(is_past_due_card_key(key, i) for i in chunk) or card_in_hand(card):
                continue
            if str(card.id) in skipped or card.id in previous:
                continue
            if getattr(card, "status", None) not in WORK_ITEM_OPEN_STATUSES:
                continue
            previous[card.id] = card.status
            _cancel_card(card, result, now)
    return previous


def publish_after_commit(db: Any, previous: Mapping[uuid.UUID, str]) -> None:
    """Raise the status events of the cards in *previous* once the caller's commit lands (#4383)."""
    if not previous:
        return
    session = getattr(db, "sync_session", None)
    if session is None:
        return
    from sqlalchemy import event

    pending = dict(previous)

    async def _publish() -> None:
        from app.services.work_item import publish_transition

        for card_id, status in pending.items():
            await publish_transition(card_id, previous_status=status)

    def _after_commit(_session: Any) -> None:
        try:
            asyncio.get_running_loop().create_task(_publish())
        except RuntimeError:  # no loop: the cards are cancelled, only their events are lost
            logger.debug("Fleet health card events not raised: no running loop")

    event.listen(session, "after_commit", _after_commit, once=True)


#: The result of a card the upgrade repair cancelled (#4383).
ORPHAN_CARD_RESULT = "Superseded at upgrade (#4383): the item this card is about is {status}."


async def cancel_orphaned_past_due_cards(db: Any, *, now: datetime | None = None) -> dict[uuid.UUID, str]:
    """Cancel the open ``past_due`` cards whose item is done or cancelled (#4383); ``{card id: previous status}``.

    The one-off repair of the cards a bulk cancellation left open before #4383. A card
    about an open item, a card about an item that no longer exists and a card in hand
    stay. Idempotent: a second call finds nothing. The caller commits.
    """
    from app.models.work_item import WorkItem

    now = now or datetime.now(UTC)
    cards = list(
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.correlation_key.like(f"{FLEET_HEALTH_PREFIX}%{PAST_DUE_CARD_SEGMENT}%"),
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                )
                .with_for_update(skip_locked=True)
            )
        ).scalars()
    )
    about: dict[uuid.UUID, uuid.UUID] = {}
    for card in cards:
        key = getattr(card, "correlation_key", None)
        if not isinstance(key, str) or not is_past_due_card(key) or card_in_hand(card):
            continue
        item_id = safe_uuid(key.rsplit(PAST_DUE_CARD_SEGMENT, 1)[-1])
        if item_id is not None:
            about[card.id] = item_id
    if not about:
        return {}
    statuses = dict(
        (await db.execute(select(WorkItem.id, WorkItem.status).where(WorkItem.id.in_(set(about.values()))))).all()
    )
    previous: dict[uuid.UUID, str] = {}
    for card in cards:
        target = about.get(card.id)
        status = statuses.get(target) if target is not None else None
        if status in WORK_ITEM_TERMINAL_STATUSES:
            previous[card.id] = card.status
            _cancel_card(card, ORPHAN_CARD_RESULT.format(status=status), now)
    return previous


__all__ = [
    "FLEET_HEALTH_PREFIX",
    "ORPHAN_CARD_RESULT",
    "PAST_DUE_CARD_SEGMENT",
    "blockers_changed",
    "cancel_orphaned_past_due_cards",
    "cancel_past_due_cards_about",
    "card_in_hand",
    "is_past_due_card",
    "is_past_due_card_key",
    "lost_blockers_result",
    "past_due_answer_due_at",
    "past_due_answer_fields",
    "past_due_card_key_pattern",
    "publish_after_commit",
    "supersede_past_due_cards",
    "supersession_result",
]
