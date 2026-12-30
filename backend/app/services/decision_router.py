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

"""One answer path for every human gate (#842, S2; human-gates.md section 6, E).

``POST /decisions/{id}/answer`` takes a decision id (``run:<uuid>``,
``flow_run:<uuid>``, ``work_item:<uuid>``, or the ``decisions`` row id),
resolves its source and hands the answer to the engine's own answer function,
the same one the old endpoints call:

- a run paused by ``request_human_input``: ``answer_paused_run`` with the
  option key (or its label) or the text as the response;
- a tool approval: ``answer_paused_run`` with one decision per pending call;
- a flow Ask-user park: ``answer_flow_park``;
- a work item waiting for a person: ``work_item.answer_work_item``.

The recipient rule is the engine's (the run's access rule, the flow's
company rule, the work item's ``recipient_clause``), so a person refused by
the old endpoint is refused here too; every refusal is written to
``decision_events`` (``refused``) when the decision row exists.

The AI condition is asked here, per decision (:mod:`app.services.decision_ai_gate`,
#7346), so every surface that answers through this router has the same rule: an
answer that starts or resumes an agent is refused while AI may not run, one that
only records a person's choice is not. :func:`dismiss_decision` ends a decision
without answering it and has no AI condition: it starts nothing.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.profile import channel_profiles
from app.models.decision import SOURCE_TYPES, Decision, DecisionEvent
from app.models.decision_hooks import answer_surface
from app.services.decision_answer_links import LINK_SURFACES

#: What an answered work item says of an answer recorded but not applied, handed to every surface.
WARNING_KEYS = ("answer_warning", "answer_warning_count", "answer_warning_agent", "answer_warning_ai_off")

#: The surfaces an answer may name; anything else is recorded as ``router``.
SURFACES: frozenset[str] = frozenset(
    {"router", "web", "inbox", "bell", "push", "mail"}
    # The in-place cards of the bots (S9, S10, S11, S12).
    | {profile.decision_card_surface for profile in channel_profiles().values() if profile.decision_card_surface}
    # The channels an answer link (S9b) is sent on.
    | LINK_SURFACES
    # An agent an administrator delegated decision answering to (#2878).
    | {"delegate"}
    # The recipient answering in a chat with the item's owning agent (#4519).
    | {"chat"}
)


@dataclass(frozen=True)
class DecisionRef:
    source_type: str
    source_id: uuid.UUID


def parse_decision_id(raw: str) -> DecisionRef | uuid.UUID:
    """``run:<uuid>`` and the like into a source; a bare uuid is a decisions row id."""
    value = (raw or "").strip()
    kind, sep, rest = value.partition(":")
    try:
        if sep:
            if kind not in SOURCE_TYPES:
                raise ValueError(kind)
            return DecisionRef(kind, uuid.UUID(rest))
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=404, detail="Decision not found") from None


async def resolve(db: AsyncSession, raw: str) -> tuple[DecisionRef, Decision | None]:
    """The source a decision id names, and its open (else latest) decisions row."""
    parsed = parse_decision_id(raw)
    if isinstance(parsed, uuid.UUID):
        row = await db.get(Decision, parsed)
        if row is None:
            raise HTTPException(status_code=404, detail="Decision not found")
        return DecisionRef(row.source_type, row.source_id), row
    row = (
        await db.execute(
            select(Decision)
            .where(Decision.source_type == parsed.source_type, Decision.source_id == parsed.source_id)
            .order_by((Decision.status == "open").desc(), Decision.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return parsed, row


def run_response(ask: dict[str, Any] | None, option: str | None, text: str | None) -> str:
    """The free-text response a run reads: the option's key (the resume spells it out), else the text."""
    key = (option or "").strip()
    if key:
        options = (ask or {}).get("options") or []
        chosen = next((o for o in options if str(o.get("key", "")).casefold() == key.casefold()), None)
        if options and chosen is None:
            raise HTTPException(status_code=400, detail=f"option {key!r} is not one of the ask's options")
        from app.services.decision_ask import NEEDS_TEXT_MESSAGE, needs_text

        if needs_text(chosen) and not (text and text.strip()):
            # The option's answer is the typed value (#4794): a run never resumes without it.
            raise HTTPException(status_code=400, detail=NEEDS_TEXT_MESSAGE)
        key = str(chosen["key"]) if chosen else key
        return f"{key}: {text.strip()}" if text and text.strip() else key
    return (text or "").strip()


async def open_decision(db: AsyncSession, source_type: str, source_id: uuid.UUID | str) -> Decision | None:
    """The open decision of a source (a run, a flow run, a work item), or ``None``."""
    try:
        sid = source_id if isinstance(source_id, uuid.UUID) else uuid.UUID(str(source_id))
    except ValueError:
        return None
    return (
        await db.execute(
            select(Decision)
            .where(Decision.source_type == source_type, Decision.source_id == sid, Decision.status == "open")
            .order_by(Decision.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _record_refusal(db: AsyncSession, row: Decision | None, user: Any, surface: str, exc: HTTPException) -> None:
    if row is None:
        return
    # The rollback expires every instance of the session (the row, and the user
    # when this request loaded it): read their ids first, a lazy refresh on an
    # AsyncSession raises MissingGreenlet.
    decision_id = row.id
    actor_id = getattr(user, "id", None)
    await db.rollback()
    db.add(
        DecisionEvent(
            decision_id=decision_id,
            event="refused",
            actor_id=actor_id,
            surface=surface,
            detail={"status": exc.status_code, "reason": str(exc.detail)[:300]},
        )
    )
    await db.commit()


async def _dispatch(
    db: AsyncSession,
    ref: DecisionRef,
    row: Decision | None,
    user: Any,
    *,
    option: str | None,
    text: str | None,
    decisions: list[Any] | None,
    surface: str,
    acting_as: str | None = None,
    ask_revision: int | None = None,
) -> dict[str, Any]:
    if ref.source_type == "run":
        from app.api.v1.assignments import answer_paused_run
        from app.api.v1.schemas.assignment import ApprovalDecision, RespondToHumanInputRequest
        from app.models.assignment import AssignmentRun

        run = await db.get(AssignmentRun, ref.source_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Decision not found")
        if run.pending_approvals:
            if decisions is None:
                verdicts: dict[str, Literal["approve", "approve_always", "reject"]] = {
                    "approve": "approve",
                    "approve_always": "approve_always",
                    "reject": "reject",
                }
                verdict = verdicts.get((option or "").strip())
                if verdict is None:
                    raise HTTPException(
                        status_code=400,
                        detail="A tool approval is answered with approve, approve_always or reject.",
                    )
                decisions = [
                    ApprovalDecision(
                        tool_call_id=p.get("tool_call_id"),
                        decision=verdict,
                        rejection_reason=(text or None) if verdict == "reject" else None,
                    )
                    for p in run.pending_approvals
                ]
            body = RespondToHumanInputRequest(decisions=decisions)
        else:
            body = RespondToHumanInputRequest(response=run_response(row.ask if row else None, option, text))
        run = await answer_paused_run(
            db, ref.source_id, user, body, surface="decision_router", answered_from=surface, acting_as=acting_as
        )
        return {"source_type": "run", "source_id": str(run.id), "status": run.status}
    if ref.source_type == "flow_run":
        from app.api.v1.flow_runs import answer_flow_park

        # The option's key, with the note after it when one is typed (#842, S6):
        # answer_flow_park reads the key back as {{ask.option}}.
        response = run_response(row.ask if row else None, option, text)
        flow_run = await answer_flow_park(db, user, str(ref.source_id), response, acting_as=acting_as)
        return {"source_type": "flow_run", "source_id": str(flow_run.id), "status": flow_run.status}
    from app.services import work_item as work_item_service
    from app.services.company_managed_writes import CompanyManagedWriteRefusedError, person_writer
    from app.services.scheduled_work_items import ScheduledWorkItemError

    try:
        item = await work_item_service.answer_work_item(
            str(ref.source_id),
            user_id=str(user.id),
            option=option,
            text=text,
            answered_by=getattr(user, "full_name", None) or getattr(user, "email", None),
            acting_as=acting_as,
            writer=person_writer(is_admin=bool(getattr(user, "is_admin", False)), user_id=user.id),
            ask_revision=ask_revision,
        )
    except (CompanyManagedWriteRefusedError, ScheduledWorkItemError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except work_item_service.WorkItemNotWaitingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(status_code=404, detail="Decision not found")
    # An answer recorded but held (#6580) or waiting for its agent (#7346) says so on every channel: the reason,
    # how many signals joined, the agent's name, and whether no agent may run to settle a held one (#7417).
    held = {k: item[k] for k in WARNING_KEYS if item.get(k)}
    return {"source_type": "work_item", "source_id": str(ref.source_id), "status": item.get("status"), **held}


async def answer_decision(
    db: AsyncSession,
    raw_id: str,
    user: Any,
    *,
    option: str | None = None,
    text: str | None = None,
    decisions: list[Any] | None = None,
    surface: str | None = None,
    acting_as: str | None = None,
    ask_revision: int | None = None,
) -> dict[str, Any]:
    """Answer the decision *raw_id* names, as *user*, through its engine.

    *acting_as* names the component that answers on *user*'s behalf (a boot
    handoff, a delegated agent), the actor of its audit row: the answer stamp
    then reads "by <acting_as> on behalf of <user>" (#2891). None for a click.
    *ask_revision* is the revision of the card *user* read: a work item whose card
    the platform widened since is not answered (409, #7131).
    """
    if not (option or (text and text.strip()) or decisions):
        raise HTTPException(status_code=400, detail="An answer needs an option, a text or decisions.")
    where = surface if surface in SURFACES else "router"
    ref, row = await resolve(db, raw_id)
    token = answer_surface.set(where)
    try:
        if row is None or row.status == "open":
            from app.services.decision_ai_gate import refuse_if_blocked

            await refuse_if_blocked(db, ref.source_type, ref.source_id, getattr(user, "id", None))
        result = await _dispatch(
            db,
            ref,
            row,
            user,
            option=option,
            text=text,
            decisions=decisions,
            surface=where,
            acting_as=(acting_as or "").strip()[:300] or None,
            ask_revision=ask_revision,
        )
    except HTTPException as exc:
        await _record_refusal(db, row, user, where, exc)
        raise
    finally:
        answer_surface.reset(token)
    if row is not None:
        # The link cards a Microsoft account sent for it show the decided state (S9b, I.4 (b), (c)),
        # and so do the cards the Google Chat app posted (S11, I.4 (d)).
        from app.services import google_chat_decision_cards as chat_cards
        from app.services.decision_graph_cards import has_sent_cards

        if await has_sent_cards(db, row.id) or await chat_cards.has_sent_cards(db, row.id):
            schedule_card_refresh(row.id)
    from app.models.decision import public_id

    return {"id": public_id(ref.source_type, ref.source_id), **result}


async def dismiss_decision(db: AsyncSession, raw_id: str, user: Any, *, surface: str | None = None) -> dict[str, Any]:
    """End the decision *raw_id* names without answering it, as *user*, through its engine (#7346).

    A paused run ends with no action taken, a parked flow run is cancelled, a
    work item is cancelled: each engine's own function and access rule. No AI
    condition, on any edition: it starts nothing, and a decision left from when
    AI was on must be able to leave the list.
    """
    from app.models.decision import public_id

    where = surface if surface in SURFACES else "router"
    ref, row = await resolve(db, raw_id)
    if row is not None and row.status != "open":
        raise HTTPException(status_code=409, detail="This decision is no longer waiting.")
    token = answer_surface.set(where)
    try:
        if ref.source_type == "run":
            from app.api.v1.assignments import dismiss_run

            status = (await dismiss_run(str(ref.source_id), user, db)).status
        elif ref.source_type == "flow_run":
            from app.api.v1.flow_runs import dismiss_flow_park

            status = (await dismiss_flow_park(db, user, str(ref.source_id))).status
        else:
            status = await _cancel_item(str(ref.source_id), user)
    except HTTPException as exc:
        await _record_refusal(db, row, user, where, exc)
        raise
    finally:
        answer_surface.reset(token)
    return {"id": public_id(ref.source_type, ref.source_id), "status": status}


async def _cancel_item(item_id: str, user: Any) -> str:
    """Cancel a work item that waits for a person, as *user*; its new status."""
    from app.services import work_item as work_item_service
    from app.services.company_managed_writes import CompanyManagedWriteRefusedError, person_writer
    from app.services.scheduled_work_items import ScheduledWorkItemError

    try:
        item = await work_item_service.complete_work_item(
            item_id,
            user_id=str(user.id),
            result="Dismissed without an answer.",
            status="cancelled",
            writer=person_writer(is_admin=bool(getattr(user, "is_admin", False)), user_id=user.id),
        )
    except (CompanyManagedWriteRefusedError, ScheduledWorkItemError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(status_code=404, detail="Decision not found")
    return str(item.get("status") or "cancelled")


#: The refreshes in flight: a reference keeps each task alive until it ends.
_REFRESHES: set[asyncio.Task[None]] = set()


def schedule_card_refresh(decision_id: uuid.UUID) -> None:
    """Update the sent link cards of *decision_id* in the background; the answer never waits for Graph."""
    from app.services.decision_graph_cards import refresh_after_answer

    task = asyncio.get_running_loop().create_task(refresh_after_answer(decision_id))
    _REFRESHES.add(task)
    task.add_done_callback(_REFRESHES.discard)
