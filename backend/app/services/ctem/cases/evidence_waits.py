# SPDX-License-Identifier: Apache-2.0

"""The evidence a case waits for."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_status
from app.services.ctem.cases import cases as rules
from app.services.ctem.core import clock
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events

#: The states of an evidence request on a case (#2798): asked, or answered (the fact read or confirmed).
EVIDENCE_REQUEST_STATES: tuple[str, ...] = ("open", "answered")


def record_evidence_request(
    db: AsyncSession,
    case: CtemCase,
    request: dict[str, Any],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    history: list[Any] | None = None,
) -> CtemCase:
    """Write an evidence request on the case (#2798): a fact scoping could not read, asked instead of a close.

    *request* is ``{what, assets, status, reader, agent, next_try_at}``: what to confirm, on which assets,
    and ``open`` (asked, the default) or ``answered`` (the fact was read or confirmed; *what* names the
    request it answers). ``reader`` (#4849) says who answers an open request: ``person`` (the default) or
    ``agent``, a fleet member reading it through a bound integration, with that ``agent`` and the loop's
    ``next_try_at``; an agent read never parks the case on a decision. ``none`` (#4877): no connected source
    reads the fact; it names the ``sources`` checked and the ``remediation`` proposed (what to do and the
    readable proof of it), never parks the case on a person and goes to the ``ctem.mobilize`` gate instead.
    One ``evidence_request`` event: ``to`` the status, ``reason`` what, ``evidence`` the assets, ``from``
    the reader of an agent read (``evidence_requests.evidence_reader_value``). While a
    request is open, the case goes to no close gate at scoping (``ctem_gate_order.close_at_scoping_refusal``).
    With *history* (the case events before this write), the request also moves the case status
    (``ctem_case_status.after_evidence_request``): an open request parks a case in scoping on the person
    asked (``waiting_decision``), the last answer sends it back to ``analyzing``. The caller commits.
    """
    from app.services.ctem.cases.evidence_requests import EVIDENCE_READERS, NO_READER, evidence_reader_value

    if not isinstance(request, dict):
        raise rules.CaseRuleError("evidence_request must be an object with what, assets and status")
    what = str(request.get("what") or "").strip()[:2000]
    assets = str(request.get("assets") or "").strip()[:2000]
    status = str(request.get("status") or "open").strip()
    if status not in EVIDENCE_REQUEST_STATES:
        raise rules.CaseRuleError(f"evidence_request.status must be one of {', '.join(EVIDENCE_REQUEST_STATES)}")
    if not what:
        raise rules.CaseRuleError("evidence_request needs what to confirm")
    if status == "open" and not assets:
        raise rules.CaseRuleError("an open evidence_request names the assets the fact is confirmed on")
    reader = str(request.get("reader") or "person").strip()
    if reader not in EVIDENCE_READERS:
        raise rules.CaseRuleError(f"evidence_request.reader must be one of {', '.join(EVIDENCE_READERS)}")
    next_try = request.get("next_try_at")
    if next_try and clock.as_utc(_parse_when(next_try)) is None:
        raise rules.CaseRuleError("evidence_request.next_try_at must be an ISO-8601 date and time")
    remediation = str(request.get("remediation") or "").strip()
    if status == "open" and reader == NO_READER and not remediation:
        raise rules.CaseRuleError(
            "an evidence_request no connected source reads (reader none) names the remediation proposed and the "
            "readable proof of it; file it as the ctem.mobilize gate, never as a person's question"
        )
    from_value = (
        evidence_reader_value(
            reader,
            str(request.get("agent") or "").strip() or None,
            _iso(_parse_when(next_try)) if next_try else None,
            sources=str(request.get("sources") or "").strip() or None,
            remediation=remediation or None,
        )
        if status == "open"
        else None
    )
    at = now or datetime.now(UTC)
    row = case_events.case_event(
        case.id,
        actor,
        "evidence_request",
        at,
        from_value=from_value,
        to_value=status,
        reason=what,
        evidence=assets or None,
    )
    db.add(row)
    if status == "open" and reader == NO_READER:
        # The case says it in plain words on its history (#4877): not readable, sources checked, remediation.
        from app.services.ctem.cases.evidence_requests import evidence_reader, unreadable_reason

        db.add(
            case_events.case_event(case.id, actor, "note", at, reason=unreadable_reason({"what": what, **evidence_reader(from_value)}))
        )
    if history is not None:
        moved = _evidence_move(case, [*history, row], at, actor=actor)
        if moved is not None:
            db.add(moved)
    return case


def _parse_when(value: object) -> datetime | None:
    """An ISO-8601 date and time (a ``Z`` suffix read as UTC), else ``None``."""
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _iso(value: datetime | None) -> str | None:
    at = clock.as_utc(value)
    return at.isoformat() if at else None


def _evidence_move(
    case: CtemCase, events: list[Any], at: datetime, *, actor: str, routed: bool = True
) -> CtemCaseEvent | None:
    """The status move the case's evidence requests imply, from its whole history (*events*); ``None``: none.

    Only the requests a person answers park a case (#4849); a case parked while its open requests are
    all agent reads goes back to ``analyzing``, its reason naming the read, the agent and the next try.
    *routed* ``False`` (#6222): no open decision item asks the person, so the case is never parked and
    a case parked on its requests goes back to ``analyzing`` (``ctem_case_status.after_evidence_request``).
    """
    from app.services.ctem.cases.evidence_requests import (
        agent_evidence_wait,
        person_evidence_requests,
        unreadable_evidence,
    )

    ordered = sorted(events, key=lambda e: clock.as_utc(e.at) or at)
    return case_status.after_evidence_request(
        case,
        at,
        pending=person_evidence_requests(ordered),
        parked=case_status.parked_on_evidence(case, events),
        actor=actor,
        agent_read=agent_evidence_wait(ordered),
        unreadable=unreadable_evidence(ordered),
        routed=routed,
    )


#: How long a case parked on an evidence request may wait for its ``ctem:evidence:<case>`` item (#6222):
#: the agent that writes the request files the item in the same run; past it the sweep sends the case back.
EVIDENCE_ITEM_GRACE = timedelta(minutes=15)


def _evidence_park_at(events: list[Any]) -> datetime | None:
    """When the case was last parked on an evidence request (its newest such move), else ``None``. Pure."""
    moves = [
        clock.as_utc(e.at)
        for e in events
        if getattr(e, "kind", None) == "state"
        and getattr(e, "to_value", None) == "waiting_decision"
        and str(getattr(e, "reason", "") or "").startswith(case_status.EVIDENCE_WAIT_LEAD)
    ]
    return max((m for m in moves if m is not None), default=None)


def evidence_routed(case: CtemCase, events: list[Any], *, has_decision: bool, now: datetime) -> bool:
    """Whether *case* may wait on its evidence requests (#6222). Pure.

    An open decision item of the case asks the person (*has_decision*), or the case was parked on its
    requests less than :data:`EVIDENCE_ITEM_GRACE` ago (the writer files the item in the same run).
    """
    if has_decision:
        return True
    if case.state != "waiting_decision":
        return False
    parked = _evidence_park_at(events)
    return parked is not None and now - parked < EVIDENCE_ITEM_GRACE


async def _cases_with_open_decision(db: AsyncSession, cases: list[CtemCase]) -> set[uuid.UUID]:
    """The ids of *cases* with an open decision item (#6222): the batched read of ``open_gates.open_gate_item_keys``.

    An open ``needs_human`` ``ctem:`` item whose key ends with the case id, or one grouped or parked behind
    another card; read without a viewer's visibility, the same read as the stall sweep.
    """

    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem.cases.decision_notes import PARKED_REASON_LEAD
    from app.services.ctem.scoping.stale_decisions import GROUPED_REASON_LEAD

    by_id = {str(case.id): case.id for case in cases}
    if not by_id:
        return set()
    rows = await db.execute(
        select(WorkItem.correlation_key).where(
            or_(
                WorkItem.needs_human.is_(True),
                WorkItem.blocked_reason.like(f"{GROUPED_REASON_LEAD}%"),
                WorkItem.blocked_reason.like(f"{PARKED_REASON_LEAD}%"),
            ),
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            or_(*(WorkItem.correlation_key.like(f"ctem:%{case_id}") for case_id in by_id)),
        )
    )
    found: set[uuid.UUID] = set()
    for key in rows.scalars().all():
        text = str(key or "")
        for case_id, case_uuid in by_id.items():
            if text.startswith("ctem:") and text.endswith(case_id):
                found.add(case_uuid)
    return found


#: The result an evidence question item is cancelled with once no person is asked anything (#4877).
UNREADABLE_QUESTION_RESULT = (
    "cancelled: no connected source reads the fact and no person is asked to collect it; "
    "the case goes to the remediation proposed (ctem.mobilize)"
)


async def cancel_unreadable_evidence_question(
    db: AsyncSession, case: CtemCase, events: list[Any], *, now: datetime | None = None
) -> int:
    """Cancel the open ``ctem:evidence:<case>`` item once no open request is a person's (#4877); how many.

    A request no connected source reads is answered by a remediation, never by a person: the card that
    asked the person is withdrawn, its decision rows cancelled. A case still holding a person's request
    keeps its card. The caller commits.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem.cases.decision_cancel import cancel_decision_rows
    from app.services.ctem.cases.evidence_requests import person_evidence_requests, unreadable_evidence

    ordered = sorted(events, key=lambda e: clock.as_utc(e.at) or datetime.now(UTC))
    if person_evidence_requests(ordered) or unreadable_evidence(ordered) is None:
        return 0
    at = now or datetime.now(UTC)
    items = (
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.correlation_key == f"{EVIDENCE_ITEM_PREFIX}{case.id}",
                    WorkItem.status.notin_(list(WORK_ITEM_TERMINAL_STATUSES)),
                )
            )
        )
        .scalars()
        .all()
    )
    for item in items:
        item.status = "cancelled"
        item.needs_human = False
        item.completed_at = at
        item.last_activity_at = at
        item.result = UNREADABLE_QUESTION_RESULT
        await cancel_decision_rows(db, item.id, "no connected source reads the fact (#4877)")
    return len(items)


#: Most cases one sweep moves on their evidence requests.
EVIDENCE_WAIT_BATCH = 200


async def sweep_evidence_waits(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Move the open cases their evidence requests disagree with; how many. The caller commits.

    A case in scoping (``new``, ``analyzing``) with an open evidence request a person answers waits
    on the person asked (``waiting_decision``); a case parked there by evidence requests that are all
    answered, or all agent reads (#4849), goes back to ``analyzing``. It migrates the cases parked
    before the move existed, repairs the cases an agent read parked before #4849 (idempotent: a case
    back in ``analyzing`` is never parked again by a read) and catches an answer written by any other
    path. No platform event: the board reads the status. A case whose open requests are all facts no
    connected source reads (#4877) has its open ``ctem:evidence:<case>`` card cancelled: no person collects.

    A question nobody holds any more is answered first (#4847): when the case has no open
    ``ctem:evidence:<case>`` item but one ended (cancelled or done without an answer event),
    every request asked at or before that item was filed gets ``answered`` with
    :data:`WITHDRAWN_EVIDENCE_REQUEST`, so the case is never parked on it again and a case
    parked on it goes back to ``analyzing``. A request asked after it, or with no item ever
    filed, is untouched.

    A case never waits for a decision nobody was asked (#6222): a case is parked only while an open
    decision item of the case asks the person, and a case parked on its requests with no open decision
    item past :data:`EVIDENCE_ITEM_GRACE` goes back to ``analyzing`` (:func:`evidence_routed`), so the
    cases parked before the fix are repaired by this sweep after the upgrade.
    """
    now = now or datetime.now(UTC)
    asked = exists().where(CtemCaseEvent.case_id == CtemCase.id, CtemCaseEvent.kind == "evidence_request")
    cases = (
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.state.in_((*case_status.EVIDENCE_PARK_FROM, "waiting_decision")),
                    CtemCase.demo.is_(False),
                    asked,
                )
                .order_by(CtemCase.updated_at.asc())
                .limit(EVIDENCE_WAIT_BATCH)
            )
        )
        .scalars()
        .all()
    )
    withdrawn_by = await _withdrawn_evidence_bounds(db, cases)
    decided = await _cases_with_open_decision(db, cases)
    moved_count = 0
    for case in cases:
        events = list((await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id))).scalars().all())
        if case.id in withdrawn_by:
            events += answer_withdrawn_evidence_requests(db, case, events, withdrawn_by[case.id], now=now)
        else:
            await cancel_unreadable_evidence_question(db, case, events, now=now)
        routed = evidence_routed(case, events, has_decision=case.id in decided, now=now)
        moved = _evidence_move(case, events, now, actor=SYSTEM_ACTOR, routed=routed)
        if moved is not None:
            db.add(moved)
            moved_count += 1
    return moved_count


#: The answer written on an evidence request whose question item ended unanswered (#4847).
WITHDRAWN_EVIDENCE_REQUEST = "obsolete: question withdrawn"


#: The correlation key prefix of a case's evidence question item (#2876).
EVIDENCE_ITEM_PREFIX = "ctem:evidence:"


async def _withdrawn_evidence_bounds(db: AsyncSession, cases: list[CtemCase]) -> dict[uuid.UUID, datetime]:
    """Per case of *cases* with no open evidence question item but an ended one: when the newest ended was filed.

    A requeue stamped on the payload counts as the filing (``ctem_case_delete.filed_at``). A case
    with an open ``ctem:evidence:<case>`` item, or with none ever filed, is absent (#4847).
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem.cases.case_delete import filed_at

    keys = {f"{EVIDENCE_ITEM_PREFIX}{case.id}": case.id for case in cases}
    if not keys:
        return {}
    rows = (
        await db.execute(
            select(WorkItem.correlation_key, WorkItem.status, WorkItem.payload, WorkItem.created_at).where(
                WorkItem.correlation_key.in_(list(keys))
            )
        )
    ).all()
    open_cases: set[uuid.UUID] = set()
    ended: dict[uuid.UUID, datetime] = {}
    for key, status, payload, created in rows:
        case_id = keys.get(key)
        if case_id is None:
            continue
        if status not in WORK_ITEM_TERMINAL_STATUSES:
            open_cases.add(case_id)
            continue
        filed = filed_at(created, payload)
        if filed is not None and (case_id not in ended or filed > ended[case_id]):
            ended[case_id] = filed
    return {case_id: at for case_id, at in ended.items() if case_id not in open_cases}


def answer_withdrawn_evidence_requests(
    db: AsyncSession, case: CtemCase, events: list[Any], filed: datetime, *, now: datetime
) -> list[CtemCaseEvent]:
    """Answer the open requests of *case* asked at or before *filed*, as withdrawn (#4847); the rows added.

    *events* is the case history; *filed* when its ended evidence question item was filed. One
    ``evidence_request`` ``answered`` event per request, actor system, evidence
    :data:`WITHDRAWN_EVIDENCE_REQUEST`. The caller commits.
    """
    from app.services.ctem.cases.evidence_requests import open_evidence_requests_asked_by

    ordered = sorted(events, key=lambda e: clock.as_utc(e.at) or now)
    rows = [
        case_events.case_event(
            case.id,
            SYSTEM_ACTOR,
            "evidence_request",
            now,
            to_value="answered",
            reason=what,
            evidence=WITHDRAWN_EVIDENCE_REQUEST,
        )
        for what in open_evidence_requests_asked_by(ordered, filed)
    ]
    for row in rows:
        db.add(row)
    return rows
