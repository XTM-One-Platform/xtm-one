# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the ticketing setting a Mobilize decision was filed under, re-read (#4421).

A case's Mobilize decision (``ctem:f1:case-mobilize:<case id>``,
``ctem:f2:mobilize:<case id>``) is sometimes filed only because the
organization's ticketing settings refused the loop's create
(``ctem_ticketing.creation_refusal``: ``create_on`` manual, or a severity the
rule does not cover), asking a person to open the ticket by hand. When the
owner then changes ``ticketing.sync.create_on`` so the loop may open it, the
card outlived its premise: a Re-check confirmed it and nothing re-read the
setting.

* :func:`with_ticketing_premise`: at the filing of a Mobilize decision, its
  payload records the premise (``ticketing_premise``: the ``create_on`` value
  and the refusal code) when the current settings refuse the case's create.
* :func:`recheck`: on one open Mobilize decision whose premise is recorded (or,
  for a decision filed before #4421, whose text quotes the refusal), re-read
  ``profile.ticketing.sync``; when the settings no longer refuse the case, the
  ticket is opened through ``sync_one`` (its ``find(correlation)`` and the
  adopted ticket of #3112 keep it to one), and once the case holds a managed
  ticket the obsolete card is cancelled with a note on the item and on the case
  history naming the setting change.
* :func:`sweep`: the same on every open Mobilize decision, from the scheduled
  ticketing pass, so a setting change is acted on without a Re-check.

A decision whose premise still holds (a P3 case under ``mobilize_p1_p2``) is
left unchanged. Never fails the write or the pass it rides on.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update

logger = logging.getLogger(__name__)

#: The payload key of the ticketing premise a Mobilize decision was filed under.
PREMISE_KEY = "ticketing_premise"
#: The correlation-key prefixes of a case's ``ctem.mobilize`` decision.
MOBILIZE_PREFIXES: tuple[str, ...] = ("ctem:f1:case-mobilize:", "ctem:f2:mobilize:")
#: The words of a decision filed before #4421 that quote the refusal (its code or its sentence).
_LEGACY_MARKERS: tuple[str, ...] = ("create_on_manual", "create_on_severity", "keep ticket creation manual")
#: The note the obsolete card is cancelled with, on the item and on the case.
LIFTED_NOTE = (
    "Ticketing settings changed: ticket creation is now {now_rule} (was {was_rule} when this decision was filed), "
    "so the loop opened ticket {ticket} itself. This decision to open it by hand is no longer needed."
)
#: The result of the cancelled item.
LIFTED_RESULT = "cancelled: the ticketing setting it was filed under changed; the loop opened ticket {ticket}"
#: The most open Mobilize decisions one sweep reads.
SWEEP_LIMIT = 100


def is_mobilize_key(correlation_key: object) -> bool:
    key = str(correlation_key or "")
    return any(key.startswith(p) for p in MOBILIZE_PREFIXES)


def _case_id(correlation_key: object) -> uuid.UUID | None:
    key = str(correlation_key or "")
    for prefix in MOBILIZE_PREFIXES:
        if key.startswith(prefix):
            try:
                return uuid.UUID(key[len(prefix) :].strip())
            except ValueError:
                return None
    return None


def premise_of(case: Any, sync: Any) -> dict[str, str] | None:
    """The premise to record for *case* under *sync*: ``{create_on, refusal}`` when the create is refused. Pure."""
    from app.services import ctem_ticketing

    refused = ctem_ticketing.creation_refusal(case, sync)
    if refused is None:
        return None
    return {"create_on": str(getattr(sync, "create_on", "") or ""), "refusal": refused["code"]}


def filed_premise(item: Any) -> dict[str, str] | None:
    """The premise *item* was filed under: its payload's, else one its text quotes (filed before #4421). Pure."""
    payload = getattr(item, "payload", None) or {}
    recorded = payload.get(PREMISE_KEY) if isinstance(payload, dict) else None
    if isinstance(recorded, dict) and recorded.get("refusal"):
        return {"create_on": str(recorded.get("create_on") or ""), "refusal": str(recorded["refusal"])}
    ask = getattr(item, "ask", None) or {}
    text = " ".join(
        str(part or "")
        for part in (
            getattr(item, "title", None),
            getattr(item, "description", None),
            getattr(item, "blocked_reason", None),
            ask.get("question") if isinstance(ask, dict) else None,
            ask.get("context") if isinstance(ask, dict) else None,
        )
    )
    if not any(marker in text for marker in _LEGACY_MARKERS):
        return None
    manual = "create_on_manual" in text or "keep ticket creation manual" in text
    return {"create_on": "manual" if manual else "", "refusal": "create_on_manual" if manual else "create_on_severity"}


def _rule(create_on: str) -> str:
    return {
        "manual": "manual",
        "mobilize_p1": "automatic for P1 cases",
        "mobilize_p1_p2": "automatic for P1 and P2 cases",
    }.get(create_on, create_on or "another rule")


def lifted_note(premise: dict[str, str], create_on: str, ticket: str) -> str:
    """The note naming the setting change (pure)."""
    return LIFTED_NOTE.format(now_rule=_rule(create_on), was_rule=_rule(premise.get("create_on", "")), ticket=ticket)


async def with_ticketing_premise(db: Any, correlation_key: object, payload: dict[str, Any] | None) -> Any:
    """*payload* with ``ticketing_premise`` for a Mobilize decision the settings filed, else as given."""
    given = payload if isinstance(payload, dict) else {}
    if PREMISE_KEY in given or not is_mobilize_key(correlation_key):
        return payload
    case_id = _case_id(correlation_key)
    if case_id is None:
        return payload
    from app.models.ctem_case import CtemCase
    from app.services import organization_context as oc

    try:
        case = await db.get(CtemCase, case_id)
        row = await oc.current_version(db, getattr(case, "organization_id", None)) if case is not None else None
        if case is None or row is None:
            return payload
        premise = premise_of(case, oc.parse_profile(row.profile).ticketing.sync)
    except Exception:  # the item is written whatever the reads answer
        logger.info("CTEM case %s: ticketing premise unreadable; decision filed without it", case_id, exc_info=True)
        return payload
    return payload if premise is None else {**given, PREMISE_KEY: premise}


async def _cancel_decision_rows(db: Any, item_id: Any, reason: str) -> None:
    """Cancel the open decision rows of the item (its card), best effort."""
    from app.models.decision import Decision, DecisionEvent

    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    update(Decision)
                    .where(
                        Decision.source_type == "work_item",
                        Decision.source_id == item_id,
                        Decision.status == "open",
                    )
                    .values(status="cancelled", updated_at=datetime.now(UTC))
                    .returning(Decision.id)
                )
            ).all()
            for (decision_id,) in rows:
                db.add(DecisionEvent(decision_id=decision_id, event="cancelled", detail={"reason": reason}))
    except Exception:
        logger.warning("Mobilize decision %s: its card could not be cancelled", item_id, exc_info=True)


async def recheck(
    db: Any, item: Any, *, base_url: str = "", now: datetime | None = None, events: Any = None
) -> dict[str, Any]:
    """Re-read the premise of one open Mobilize decision *item*; act when the settings no longer refuse. The caller commits.

    Answers ``{"outcome": ...}``: ``not_mobilize``, ``no_premise``, ``still_refused``
    (the card stays unchanged), ``not_connected``, ``not_opened`` (the create did
    not leave a managed ticket: a cap, an error; the card stays) or ``lifted``
    (``ticket`` named, the item cancelled with its note).
    """
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES
    from app.services import ctem_ticketing
    from app.services import organization_context as oc
    from app.services.work_item import stamped_note

    now = now or datetime.now(UTC)
    if not is_mobilize_key(getattr(item, "correlation_key", None)) or item.status in WORK_ITEM_TERMINAL_STATUSES:
        return {"outcome": "not_mobilize"}
    premise = filed_premise(item)
    if premise is None:
        return {"outcome": "no_premise"}
    case_id = _case_id(item.correlation_key)
    case = await db.get(CtemCase, case_id) if case_id is not None else None
    if case is None:
        return {"outcome": "no_premise"}
    row = await oc.current_version(db, case.organization_id)
    if row is None:
        return {"outcome": "not_connected"}
    sync = oc.parse_profile(row.profile).ticketing.sync
    if ctem_ticketing.creation_refusal(case, sync) is not None:
        return {"outcome": "still_refused", "create_on": str(getattr(sync, "create_on", "") or "")}
    answer = await ctem_ticketing.sync_one(db, case, create=True, events=events, base_url=base_url, now=now)
    if not answer.get("connected"):
        return {"outcome": "not_connected"}
    ticket = ctem_ticketing.managed_ticket(case)
    if not ticket or not ticket.get("key"):
        return {"outcome": "not_opened", "notes": answer.get("notes") or []}
    create_on = str(getattr(sync, "create_on", "") or "")
    text = lifted_note(premise, create_on, str(ticket["key"]))
    note = stamped_note(text, now)
    item.description = f"{note}\n\n{item.description}" if item.description else note
    item.status = "cancelled"
    item.needs_human = False
    item.completed_at = now
    item.last_activity_at = now
    item.result = LIFTED_RESULT.format(ticket=ticket["key"])
    item.payload = {**(item.payload or {}), PREMISE_KEY: {**premise, "lifted_by": create_on, "ticket": ticket["key"]}}
    db.add(CtemCaseEvent(case_id=case.id, actor="system", kind="note", at=now, reason=text))
    await _cancel_decision_rows(db, item.id, "ticketing setting changed")
    return {"outcome": "lifted", "ticket": ticket["key"]}


async def open_mobilize_decisions(db: Any) -> list[Any]:
    """The open Mobilize decisions (``needs_human``), oldest first, at most :data:`SWEEP_LIMIT`."""
    from sqlalchemy import or_

    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    rows = await db.execute(
        select(WorkItem)
        .where(
            WorkItem.needs_human.is_(True),
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            or_(*(WorkItem.correlation_key.startswith(p, autoescape=True) for p in MOBILIZE_PREFIXES)),
        )
        .order_by(WorkItem.created_at)
        .limit(SWEEP_LIMIT)
    )
    return list(rows.scalars())


async def sweep(db: Any, *, base_url: str = "", now: datetime | None = None, events: Any = None) -> dict[str, int]:
    """:func:`recheck` on every open Mobilize decision with a premise. The caller commits."""
    counts = {"read": 0, "lifted": 0, "still_refused": 0, "errors": 0}
    for item in await open_mobilize_decisions(db):
        if filed_premise(item) is None:
            continue
        counts["read"] += 1
        try:
            async with db.begin_nested():
                outcome = await recheck(db, item, base_url=base_url, now=now, events=events)
        except Exception:
            counts["errors"] += 1
            logger.warning("Mobilize decision %s: premise re-check failed", getattr(item, "id", None), exc_info=True)
            continue
        if outcome["outcome"] in ("lifted", "still_refused"):
            counts[outcome["outcome"]] += 1
    return counts


__all__ = [
    "LIFTED_NOTE",
    "MOBILIZE_PREFIXES",
    "PREMISE_KEY",
    "filed_premise",
    "is_mobilize_key",
    "lifted_note",
    "open_mobilize_decisions",
    "premise_of",
    "recheck",
    "sweep",
    "with_ticketing_premise",
]
