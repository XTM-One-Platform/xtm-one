# SPDX-License-Identifier: Apache-2.0

"""Who cancels the remediation decision of a case, recorded by the platform at the cancel (#7462).

An agent never says itself that nobody asked for its cancel: the platform reads it from the run that cancels.
The card counts as withdrawn (``cancel_holds.AGENT_WITHDREW``) only when all of this is certain:

- an agent filed it and nobody answered it, a kept or set-aside answer included;
- the cancel comes from an assignment run (never a chat) that no person started, answered or approved a call of,
  its parent runs included;
- that run started before the card existed, or on a schedule, a timer or an event of the case no person asked for;
- no run of the chain was started on a work item outside the case, whose notes reach it while it runs;
- since the card was filed, no person wrote on an item of the case or in the case history, and no agent did from
  a chat.

Anything else is ``cancel_holds.AGENT``: the cancel holds as a person's (#4312).

Each new card asks the person again, so a case has at most ``case_routing.MAX_ASKS`` cards withdrawn between two
changes of its facts. Past it the withdrawal is refused, never the filing: the case keeps its open decision, which
is corrected in place without asking again.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assignment import AssignmentRun
from app.models.ctem_case import CtemCaseEvent
from app.models.user import User
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services.ctem.cases import cancel_holds, risk_facts
from app.services.ctem.cases.case_routing import MAX_ASKS
from app.services.ctem.cases.case_stall import REMEDIATION_KEY_PREFIX
from app.services.ctem.core import clock
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.scoping import case_history, loop_requests, open_cases, stale_decisions
from app.services.work_item_note_steering import held_item_of

#: The runs whose start carries no conversation: what they were started with is stored, whole, on the run.
_UNATTENDED_TYPES = frozenset({"platform_event", "schedule", "work_item"})
#: The events that say what happened to a case or a signal, never what a person said about a card.
_FACT_EVENTS = ("ctem_case.", "ctem_signal.")
_TIMER_EVENT = "timer.due"
#: The case history kinds that carry a person's words.
_SPOKEN_KINDS = ("note", "state", loop_requests.LOOP_REQUESTED)
#: Parent runs read above the one that cancels.
_MAX_PARENTS = 10


def _case_id(item: Any) -> uuid.UUID | None:
    key = str(getattr(item, "correlation_key", None) or "")
    if not key.startswith(REMEDIATION_KEY_PREFIX):
        return None
    try:
        return uuid.UUID(key.removeprefix(REMEDIATION_KEY_PREFIX))
    except ValueError:
        return None


def _since(value: object, filed_at: datetime) -> bool:
    """Whether the ISO time *value* is at or after *filed_at*; one that cannot be read counts as after (pure)."""
    if not value:
        return False
    try:
        at = clock.as_utc(datetime.fromisoformat(str(value)))
    except ValueError:
        return True
    return at is None or at >= filed_at


def mark_spoken(item: Any, writer: Any, run_ids: Sequence[object] | None, now: datetime) -> None:
    """Record that a note on an item of a case carries a person's words: theirs, or an agent's from a chat.

    An agent's turn in a chat has no run (*run_ids* is empty): what it writes may be what the person asked for.
    """
    if stale_decisions.case_id_of_key(getattr(item, "correlation_key", None)) is None:
        return
    from_chat = getattr(writer, "agent_id", None) is not None and run_ids is not None and not run_ids
    if getattr(writer, "is_person", False) or from_chat:
        item.payload = {**dict(item.payload or {}), cancel_holds.SPOKEN_AT_KEY: now.isoformat()}


async def _only_items_of(db: AsyncSession, case_id: uuid.UUID, payloads: Sequence[object]) -> bool:
    """Whether every work item the trigger *payloads* name is of the case: there alone a person's note is marked."""
    named = {item for payload in payloads if (item := held_item_of(payload))}
    if not named:
        return True
    keys = await db.execute(select(WorkItem.correlation_key).where(cast(WorkItem.id, String).in_(named)))
    found = [stale_decisions.case_id_of_key(key) for key in keys.scalars()]
    return len(found) == len(named) and all(str(of) == str(case_id) for of in found)


async def _root_runs(db: AsyncSession, run_ids: Sequence[object], case_id: uuid.UUID) -> list[Any] | None:
    """The runs at the top of *run_ids*' chains, ``None`` when a person may have spoken to one or a chain is not whole."""
    wanted = {uuid.UUID(str(r)) for r in run_ids if r}
    roots: list[Any] = []
    for _ in range(_MAX_PARENTS):
        if not wanted:
            return roots or None
        rows = (
            await db.execute(
                select(
                    AssignmentRun.id,
                    AssignmentRun.parent_run_id,
                    AssignmentRun.trigger_context,
                    AssignmentRun.trigger_payload,
                    AssignmentRun.triggered_by_user_id,
                    AssignmentRun.human_input_question,
                    AssignmentRun.human_input_response,
                    AssignmentRun.human_input_history,
                    AssignmentRun.approval_decisions,
                    AssignmentRun.started_at,
                    AssignmentRun.created_at,
                ).where(AssignmentRun.id.in_(wanted))
            )
        ).all()
        for run in rows:
            if (
                run.triggered_by_user_id
                or run.human_input_question
                or run.human_input_response
                or run.human_input_history
                or run.approval_decisions
            ):
                return None
        if not await _only_items_of(db, case_id, [run.trigger_payload for run in rows]):
            return None
        roots += [run for run in rows if run.parent_run_id is None]
        # The ids given may name a background task beside its run; a parent is always a run.
        wanted = {run.parent_run_id for run in rows if run.parent_run_id is not None}
    return None


def _started_without_a_word(run: Any, filed_at: datetime) -> bool:
    """Whether what started *run* cannot be a person's word about a card filed at *filed_at* (pure)."""
    context = run.trigger_context if isinstance(run.trigger_context, Mapping) else {}
    kind = context.get("type")
    if kind not in _UNATTENDED_TYPES:
        return False
    started = clock.as_utc(run.started_at or run.created_at)
    if started is not None and started <= filed_at:
        return True  # nobody speaks about a card that does not exist yet
    if kind == "schedule":
        return True
    event = str(context.get("event") or "")
    if kind != "platform_event" or not (event == _TIMER_EVENT or event.startswith(_FACT_EVENTS)):
        return False
    payload = run.trigger_payload if isinstance(run.trigger_payload, Mapping) else {}
    return payload.get("requested_by") in (None, "", SYSTEM_ACTOR)


async def _spoken_since(db: AsyncSession, case_id: uuid.UUID, filed_at: datetime) -> bool:
    """Whether a person wrote on an item of the case or in its history since *filed_at*."""
    payloads = await db.execute(
        select(WorkItem.payload).where(
            WorkItem.correlation_key.like(stale_decisions.DECISION_PREFIX + "%" + str(case_id)),
            WorkItem.updated_at >= filed_at,
        )
    )
    for payload in payloads.scalars():
        data = payload if isinstance(payload, Mapping) else {}
        asked, answer = data.get("_ask"), data.get("answer")
        times = [data.get(cancel_holds.SPOKEN_AT_KEY)]
        times.append(asked.get("at") if isinstance(asked, Mapping) else None)
        times.append(answer.get("answered_at") if isinstance(answer, Mapping) and answer.get("text") else None)
        if any(_since(at, filed_at) for at in times):
            return True
    actors = await db.execute(
        select(CtemCaseEvent.actor)
        .where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind.in_(_SPOKEN_KINDS), CtemCaseEvent.at >= filed_at)
        .distinct()
    )
    people = set()
    for actor in actors.scalars():
        try:
            people.add(uuid.UUID(str(actor)))
        except ValueError:
            continue
    return bool(people) and (await db.execute(select(User.id).where(User.id.in_(people)).limit(1))).first() is not None


async def _withdrawn(
    db: AsyncSession, item: Any, payload: Mapping[str, Any], case_id: uuid.UUID, run_ids: Sequence[object] | None
) -> bool:
    """Whether it is certain that no person asked for this cancel of *item* by its agent."""
    filed_at = clock.as_utc(getattr(item, "created_at", None))
    if filed_at is None or getattr(item, "created_by_agent_id", None) is None or not run_ids:
        return False
    if payload.get("answer") or payload.get("kept_answer_set_aside"):
        return False
    roots = await _root_runs(db, run_ids, case_id)
    if not roots or not all(_started_without_a_word(run, filed_at) for run in roots):
        return False
    return not await _spoken_since(db, case_id, filed_at)


def _times(payload: object) -> list[str]:
    raw = payload.get(cancel_holds.WITHDRAWN_AT_KEY) if isinstance(payload, Mapping) else None
    return [str(at) for at in raw] if isinstance(raw, list) else []


async def _refuse_past_the_bound(db: AsyncSession, item: Any, case_id: uuid.UUID) -> None:
    """``ValueError`` when the case already had :data:`MAX_ASKS` cards withdrawn since its facts last changed."""
    events = (await case_history.events_of(db, [case_id])).get(case_id, [])
    changed = risk_facts.last_fact_change(list(events))
    payloads = await db.execute(select(WorkItem.payload).where(WorkItem.correlation_key == item.correlation_key))
    times = [at for payload in payloads.scalars() for at in _times(payload)]
    count = sum(1 for at in times if changed is None or _since(at, changed))
    if count >= MAX_ASKS:
        raise ValueError(
            f"{count} remediation cards of this case were withdrawn unanswered since its facts last changed, and each "
            "new one asks the person again: this card stays open. Correct it in place with update_work_item and a new "
            "ask that keeps its question; nothing was written"
        )


async def record_cancel(
    db: AsyncSession, item: Any, writer: Any, run_ids: Sequence[object] | None, now: datetime
) -> None:
    """Mark who cancels *item*, the remediation decision of a case, just moved to ``cancelled``; the caller commits.

    Any other item writes nothing. ``ValueError`` past the bound of withdrawn cards, nothing written.
    """
    case_id = _case_id(item)
    if case_id is None:
        return
    # The cancel takes the row's lock, then the payload is read as committed: an answer a person gave while the
    # agent was cancelling is seen, never overwritten by the mark.
    await db.flush()
    stored = (await db.execute(select(WorkItem.payload).where(WorkItem.id == item.id))).scalar_one_or_none()
    payload = {k: v for k, v in dict(stored or {}).items() if k != cancel_holds.CANCELLED_BY_KEY}
    if getattr(writer, "is_person", False):
        payload[cancel_holds.CANCELLED_BY_KEY] = cancel_holds.PERSON
    elif getattr(writer, "agent_id", None) is not None:
        if await _withdrawn(db, item, payload, case_id, run_ids):
            await _refuse_past_the_bound(db, item, case_id)
            payload[cancel_holds.CANCELLED_BY_KEY] = cancel_holds.AGENT_WITHDREW
            payload[cancel_holds.WITHDRAWN_AT_KEY] = [*_times(payload), now.isoformat()]
        else:
            payload[cancel_holds.CANCELLED_BY_KEY] = cancel_holds.AGENT
    item.payload = payload


async def reopen(db: AsyncSession, item: Any) -> None:
    """Clear who cancelled *item*, reopened; ``ValueError`` when its case already has an open remediation decision.

    The case row is read locked, as the filing reads it, so a card filed meanwhile is seen.
    """
    case_id = _case_id(item)
    if case_id is None:
        return
    await open_cases.locked_case(db, case_id)
    other = (
        await db.execute(
            select(WorkItem.id)
            .where(
                WorkItem.correlation_key == literal(item.correlation_key),
                WorkItem.id != item.id,
                WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if other is not None:
        raise ValueError(
            f"this case already has an open remediation decision, work item {other}: a case has one at a time. "
            "Correct that one with update_work_item and a new ask; nothing was written"
        )
    if isinstance(item.payload, Mapping) and cancel_holds.CANCELLED_BY_KEY in item.payload:
        item.payload = {k: v for k, v in item.payload.items() if k != cancel_holds.CANCELLED_BY_KEY}


__all__ = ["mark_spoken", "record_cancel", "reopen"]
