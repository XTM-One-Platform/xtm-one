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

import json
import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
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


__all__ = [
    "FLEET_HEALTH_PREFIX",
    "PAST_DUE_CARD_SEGMENT",
    "blockers_changed",
    "card_in_hand",
    "is_past_due_card_key",
    "lost_blockers_result",
    "past_due_card_key_pattern",
    "supersede_past_due_cards",
    "supersession_result",
]
