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

"""The "Waiting for you" inbox: every open decision of a person, whatever asked it (#842, S5).

``dev-docs/human-gates.md`` section 4 (C): one list across the four gates (a
run's question, a tool approval, a flow Ask-user park, a work item), oldest
deadline first then oldest asked, one indexed read of ``decisions`` on
(``recipient``, ``status``, ``deadline``) and no model call. The companion
inbox and the home notice read the same list.

The caller's recipients follow the one recipient rule of section 6: the
decisions addressed to them (``user:<id>``), to one of their groups
(``group:<id>``), to every member (``company``) and, for an administrator, to
the administrators (``admins``).

The list is served only while the read switch is on (section 8, migration
contract step 3): the setting AND a complete backfill count check. The count
check walks every open gate, so its verdict is kept :data:`SWITCH_TTL_SECONDS`
per process; the answer says ``enabled: false`` with the reason otherwise and
the readers keep their per-engine views.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, not_, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement, cast
from sqlalchemy.types import Text

from app.core.json_sql import when_json_parseable
from app.models.decision import Decision, public_id

#: Seconds a read switch verdict is reused by this process.
SWITCH_TTL_SECONDS = 60.0
#: The most rows one read answers.
MAX_LIMIT = 200

_switch_cache: dict[str, Any] = {}


@dataclass(frozen=True)
class SourceNames:
    """What a row shows of its source: where it comes from, the asking agent, the flow a link needs."""

    origin: str | None = None
    agent: str | None = None
    flow_id: uuid.UUID | None = None
    #: The drafted artefacts a work item decision shows as artifacts (#5742).
    artifacts: tuple[dict[str, Any], ...] = ()
    #: The answer a work item decision holds without applying it (#6580).
    held_answer: dict[str, Any] | None = None


async def inbox_switch(db: AsyncSession, *, now: float | None = None) -> dict[str, Any]:
    """The read switch (``decision_backfill.read_switch``), its verdict reused for a minute."""
    from app.core.config import settings
    from app.services.decision_backfill import read_switch

    if not settings.decisions_read_enabled:
        return {"on": False, "reason": "DECISIONS_READ_ENABLED is off"}
    clock = time.monotonic() if now is None else now
    cached = _switch_cache.get("verdict")
    if cached is not None and clock - _switch_cache.get("at", 0.0) < SWITCH_TTL_SECONDS:
        return dict(cached)
    conn = await db.connection()
    verdict = await conn.run_sync(lambda sync_conn: read_switch(sync_conn, enabled=True))
    answer = {"on": bool(verdict.get("on")), "reason": verdict.get("reason")}
    _switch_cache.update(verdict=answer, at=clock)
    return answer


async def recipients_of(db: AsyncSession, user: Any) -> list[str]:
    """The recipient keys a decision may name to reach *user* (section 6)."""
    from app.api.v1.helpers import get_user_group_ids

    keys = [f"user:{user.id}", "company"]
    keys += [f"group:{group_id}" for group_id in await get_user_group_ids(db, user.id)]
    if getattr(user, "is_admin", False):
        keys.append("admins")
    return keys


async def _source_names(db: AsyncSession, rows: list[Decision]) -> dict[tuple[str, uuid.UUID], SourceNames]:
    """One read per source type: the assignment, flow or item a row comes from and its agent."""
    from app.models.agent import Agent
    from app.models.assignment import Assignment, AssignmentRun
    from app.models.flow import Flow
    from app.models.flow_run import FlowRun
    from app.models.work_item import WorkItem
    from app.services.ctem.decisions.decision_retarget import held_answer
    from app.services.decision_artifacts import decision_artifacts
    from app.services.work_item_held_answer import held_answers_wait

    by_type: dict[str, list[uuid.UUID]] = {}
    for row in rows:
        by_type.setdefault(row.source_type, []).append(row.source_id)
    names: dict[tuple[str, uuid.UUID], SourceNames] = {}
    if ids := by_type.get("run"):
        result = await db.execute(
            select(AssignmentRun.id, Assignment.name, Agent.name)
            .join(Agent, Agent.id == AssignmentRun.agent_id)
            .outerjoin(Assignment, Assignment.id == AssignmentRun.assignment_id)
            .where(AssignmentRun.id.in_(ids))
        )
        for run_id, assignment_name, agent_name in result.all():
            names[("run", run_id)] = SourceNames(origin=assignment_name or agent_name, agent=agent_name)
    if ids := by_type.get("flow_run"):
        result = await db.execute(
            select(FlowRun.id, Flow.id, Flow.name).join(Flow, Flow.id == FlowRun.flow_id).where(FlowRun.id.in_(ids))
        )
        for run_id, flow_id, flow_name in result.all():
            names[("flow_run", run_id)] = SourceNames(origin=flow_name, flow_id=flow_id)
    if ids := by_type.get("work_item"):
        result = await db.execute(
            select(WorkItem.id, WorkItem.title, Agent.name, WorkItem.payload, WorkItem.description)
            .outerjoin(Agent, Agent.id == WorkItem.owner_agent_id)
            .where(WorkItem.id.in_(ids))
        )
        ai_off = await held_answers_wait(db)
        for item_id, title, agent_name, payload, description in result.all():
            names[("work_item", item_id)] = SourceNames(
                origin=title,
                agent=agent_name,
                artifacts=tuple(decision_artifacts(payload, title=title or "", description=description)),
                held_answer=held_answer(payload, ai_off=ai_off),
            )
    return names


def fleet_decisions_clause(fleet_id: uuid.UUID):
    """The open decisions a fleet raised: sources of its current home members (#1493).

    A run of a home member (its ``agent_id``) and a work item a home member owns
    or created. A flow run is not listed: a flow has no agent column to tie it
    to a member. Resolved when the query runs, so a row follows
    the agents in the fleet now, the population of the fleet's other lists
    (:func:`app.services.fleet_views.fleet_scope_clause`).
    """
    from sqlalchemy import and_, or_

    from app.models.assignment import AssignmentRun
    from app.models.work_item import WorkItem
    from app.services.fleet_views import fleet_scope_clause

    runs = select(AssignmentRun.id).where(fleet_scope_clause(AssignmentRun.agent_id, fleet_id))
    items = select(WorkItem.id).where(
        or_(
            fleet_scope_clause(WorkItem.owner_agent_id, fleet_id),
            fleet_scope_clause(WorkItem.created_by_agent_id, fleet_id),
        )
    )
    return or_(
        and_(Decision.source_type == "run", Decision.source_id.in_(runs)),
        and_(Decision.source_type == "work_item", Decision.source_id.in_(items)),
    )


def answer_recorded_clause(*, held_waits: bool) -> ColumnElement[bool]:
    """SQL: a work item decision whose item a person answered and that owes them nothing more.

    The item keeps its ``needs_human`` flag and its decision row stays open after a
    ``keeps_waiting`` answer (#1719, #2500) or a held one (#7417). The inbox leaves
    both out with the very clause the "Waiting for me" filter and its count use
    (:func:`app.services.work_item_held_answer.answer_recorded_clause`), so the view
    and the chip read one source of truth.
    """
    from app.models.work_item import WorkItem
    from app.services.work_item_held_answer import answer_recorded_clause as item_clause

    answered = select(WorkItem.id).where(item_clause(held_waits=held_waits))
    return and_(Decision.source_type == "work_item", Decision.source_id.in_(answered))


def demo_card_decisions_clause() -> ColumnElement[bool]:
    """SQL: a work item decision whose item is a demo copy's gate card (#4385).

    The inbox leaves it out, as the "Waiting for me" count does
    (:func:`app.services.ctem.cases.case_demo.demo_card_clause`): the copy's page shows it and answers it.
    """
    from app.models.work_item import WorkItem
    from app.services.ctem.cases.case_demo import demo_card_clause

    demo_cards = select(WorkItem.id).where(demo_card_clause())
    return and_(Decision.source_type == "work_item", Decision.source_id.in_(demo_cards))


async def _blocked_rows(
    db: AsyncSession, user: Any, rows: list[Decision]
) -> tuple[dict[str, str] | None, set[tuple[str, uuid.UUID]], set[tuple[str, uuid.UUID]]]:
    """``(reason, sources blocked, blocked sources the user may dismiss)`` while AI may not run (#7346).

    The rule the answer route applies (:mod:`app.services.decision_ai_gate`), so
    the list never offers an answer the platform then refuses. A run or a work
    item is dismissed by whoever it is addressed to; a flow run is cancelled,
    which needs control of it (:func:`flow_runs.may_dismiss_flow_park`).
    """
    from app.api.v1.flow_runs import may_dismiss_flow_park
    from app.services.decision_ai_gate import blocked_sources, current_block

    block = await current_block(db, user.id) if rows else None
    if block is None:
        return None, set(), set()
    blocked = await blocked_sources(db, [(row.source_type, row.source_id) for row in rows], block)
    dismissable = {
        (kind, source_id)
        for kind, source_id in blocked
        if kind != "flow_run" or await may_dismiss_flow_park(db, user, str(source_id))
    }
    return block.as_dict(), blocked, dismissable


def present(
    row: Decision,
    names: SourceNames,
    *,
    can_answer: bool = True,
    answer_blocked: dict[str, str] | None = None,
    can_dismiss: bool = False,
) -> dict[str, Any]:
    """One inbox row: the columns of section 4 and what the card and the link need."""
    from app.services.decision_links import decision_link

    ask = row.ask if isinstance(row.ask, dict) else {}
    return {
        "id": public_id(row.source_type, row.source_id),
        "source_type": row.source_type,
        "source_id": str(row.source_id),
        "kind": row.kind,
        "question": str(ask.get("question") or ""),
        "ask": ask,
        "origin": names.origin,
        "agent": names.agent,
        "asked_at": row.created_at.isoformat() if row.created_at else None,
        "deadline": row.deadline.isoformat() if row.deadline else None,
        "link": decision_link(row.source_type, row.source_id, flow_id=names.flow_id),
        # False on a fleet read for a decision addressed to someone else: shown read only (#1493).
        "can_answer": can_answer,
        # Why nobody can answer it now (#7346): read only with the reason until AI is back. ``can_dismiss``
        # is whether the reader may end it without an answer meanwhile.
        "answer_blocked": answer_blocked,
        "can_dismiss": can_dismiss,
        # The drafted rules the decision approves, shown as artifacts on the card (#5742).
        "artifacts": list(names.artifacts),
        # Recorded, not applied: the card shows it and why, instead of the options (#6580).
        "held_answer": names.held_answer,
    }


def _reaches(row: Any, keys: list[str], groups: list[str]) -> bool:
    """Whether a decision row is addressed to the caller: its recipient key, or one of its groups (#1748)."""
    if row.recipient in keys:
        return True
    listed = (row.ask or {}).get("recipient_groups") if isinstance(row.ask, dict) else None
    return bool(listed) and any(str(g) in groups for g in listed)


async def waiting_for(
    db: AsyncSession,
    user: Any,
    *,
    limit: int = 50,
    fleet_id: uuid.UUID | None = None,
    every_recipient: bool = False,
) -> dict[str, Any]:
    """The open decisions *user* may answer, soonest deadline first, then oldest asked.

    With *fleet_id*, only the decisions that fleet raised (:func:`fleet_decisions_clause`,
    the fleet's Approval tab, #1493). *every_recipient* (the caller manages the fleet,
    checked by the route) also lists the fleet's decisions addressed to someone else,
    each marked ``can_answer: false``: shown read only, never hidden silently.
    """
    from app.services.work_item_held_answer import held_answers_wait

    switch = await inbox_switch(db)
    if not switch["on"]:
        return {"enabled": False, "reason": switch["reason"], "items": []}
    keys = await recipients_of(db, user)
    # A keep-waiting answer (#2500) or a held one (#7417) leaves the row open but owes the person nothing.
    held_waits = await held_answers_wait(db)
    query = select(Decision).where(
        Decision.status == "open",
        not_(answer_recorded_clause(held_waits=held_waits)),
        not_(demo_card_decisions_clause()),
    )
    if fleet_id is not None:
        query = query.where(fleet_decisions_clause(fleet_id))
    groups = [k.partition(":")[2] for k in keys if k.startswith("group:")]
    reach = Decision.recipient.in_(keys)
    if groups:
        # A decision addressed to several groups names them all in its ask (#1748).
        reach = or_(
            reach,
            Decision.recipient.like("group:%")
            # A row whose ask PostgreSQL cannot parse is left out, never aborting the inbox.
            & when_json_parseable(
                Decision.ask,
                cast(Decision.ask, JSONB)["recipient_groups"].has_any(cast(groups, ARRAY(Text))),
            ),
        )
    if fleet_id is None or not every_recipient:
        query = query.where(reach)
    rows = list(
        (
            await db.execute(
                query.order_by(Decision.deadline.asc().nulls_last(), Decision.created_at.asc()).limit(
                    max(1, min(limit, MAX_LIMIT))
                )
            )
        ).scalars()
    )
    names = await _source_names(db, rows)
    reason, blocked, dismissable = await _blocked_rows(db, user, rows)
    items = []
    for row in rows:
        source = (row.source_type, row.source_id)
        mine = _reaches(row, keys, groups)
        items.append(
            present(
                row,
                names.get(source, SourceNames()),
                can_answer=mine,
                answer_blocked=reason if source in blocked else None,
                can_dismiss=mine and source in dismissable,
            )
        )
    if fleet_id is None:
        # The home notice also counts the person's ownerless items left open past their due
        # date (``work_item._waits_for_person_clause``): Review lists them here too (#6243).
        listed = {row.source_id for row in rows if row.source_type == "work_item"}
        past_due = await past_due_rows(db, user, exclude=listed, limit=limit)
        if past_due:
            items = sorted(items + past_due, key=_inbox_order)[: max(1, min(limit, MAX_LIMIT))]
    return {"enabled": True, "reason": None, "items": items}


def _inbox_order(item: dict[str, Any]) -> tuple[bool, str, str]:
    """The list's order: soonest deadline first (none last), then oldest asked."""
    deadline = item.get("deadline")
    return (deadline is None, deadline or "", item.get("asked_at") or "")


async def past_due_rows(
    db: AsyncSession, user: Any, *, exclude: set[uuid.UUID] | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    """The caller's ownerless work items open past their due date, as inbox rows (#6243).

    The second branch of ``work_item._waits_for_person_clause``: nobody but the person can
    act on such an item, so the home notice counts it. It has no decision to answer: its
    row (``kind`` ``past_due``) opens the item itself. *exclude* drops the items a decision
    row already lists.
    """
    from datetime import UTC, datetime

    from app.models.work_item import WorkItem
    from app.services.ctem.cases.case_demo import demo_card_clause
    from app.services.decision_links import work_item_link
    from app.services.work_item_case_decision_fold import unowned_dated_clause
    from app.services.work_item_plain_label import waiting_item_label

    query = (
        select(WorkItem.id, WorkItem.title, WorkItem.ask, WorkItem.due_at, WorkItem.created_at)
        .where(
            WorkItem.user_id == user.id,
            WorkItem.action_mode.is_(None),
            not_(demo_card_clause()),
            unowned_dated_clause(datetime.now(UTC)),
        )
        .order_by(WorkItem.due_at.asc(), WorkItem.id.asc())
        .limit(max(1, min(limit, MAX_LIMIT)))
    )
    if exclude:
        query = query.where(WorkItem.id.notin_(list(exclude)))
    rows: list[dict[str, Any]] = []
    for item_id, title, ask, due_at, created_at in (await db.execute(query)).all():
        label = waiting_item_label(ask, title) or title or ""
        rows.append(
            {
                "id": f"past_due:{item_id}",
                "source_type": "work_item",
                "source_id": str(item_id),
                "kind": "past_due",
                "question": label,
                "ask": {},
                # The title is already the row's question: From reads the kind alone.
                "origin": None,
                "agent": None,
                "asked_at": created_at.isoformat() if created_at else None,
                "deadline": due_at.isoformat() if due_at else None,
                "link": work_item_link(item_id),
                # Nothing to answer: the row opens the item.
                "can_answer": False,
                "answer_blocked": None,
                "can_dismiss": False,
                "artifacts": [],
                "held_answer": None,
            }
        )
    return rows
