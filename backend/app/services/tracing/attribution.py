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

"""Who a trace's usage counts for, and the department it lands in: one rule, one module.

A trace keeps the ``user_id`` its producer sent; many have none (an assignment
run, a sub-agent, a webhook, a channel message, a background copy). The person
the usage is ATTRIBUTED to is resolved by the first rule that names someone:

* ``user`` - the trace's own user;
* ``assignment`` - its assignment run's acting identity (the person who
  triggered it, else the run-as user, else the assignment owner:
  ``AssignmentRun.user_id``), else the assignment's owner;
* ``parent`` - the person its parent trace is attributed to (a sub-agent, a
  consulted agent, a flow step), resolved the same way up the chain;
* ``conversation`` - the owner of its conversation;
* ``agent_owner`` - the owner of its agent (a webhook, a channel bot);

and otherwise nobody, for a reason (:data:`RESIDUAL_ATTRIBUTIONS`):
``unknown`` (it names an agent, a run or a parent that no longer resolves to a
person), ``anonymous_web`` (a conversation with no person behind it),
``system`` (nothing to attribute: the platform's own calls).

The department is resolved when the trace is written, stored with it so a
later move does not rewrite history, and only once a department exists: until
then it is left unresolved for the backfill to resolve from the first mapping.
It is the department of the person an administrator charges the agent to, its
CARRIER (#6669, ``services/agent_carriers.py``), in force at the time of the
trace; else of the agent's OWNER (#6650), whoever used the agent and
however it was started: the owner is accountable for the whole cost, as they
are for the quota (``services/agent_ownership.py``, one rule for both). A
consulted agent or a sub-agent counts for its own owner; an owner with no
department reads Unassigned, never the user's department. A past trace counts
for the owner at its time, so a transfer never moves past cost. The person it
is attributed to does not change: the user dimension says who used it.

The General Assistant and the built-in agents with no carrier have no accountable owner. Their
usage counts for the attributed person's department, except with no acting
person behind it (#6349), when it counts for the one the agent SERVES:

* such usage is a trace of an unattended assignment run (no person triggered
  it, it is not a per-person fan-out, and it acts as its owner), a trace
  attributed to its agent's owner (a webhook, a channel bot), or the child of
  a trace placed that way;
* its department is the built-in agent's ``cost_department_id`` (the run's
  agent for a run), else its home fleet's, else the owner's. On any other
  agent or fleet, and on one a carrier is charged for, the stored cost
  department is not applied: the carrier always wins.

The task of an external A2A partner acts as the user an administrator chose for
the exposed agent (``a2a/run_as.py``): the choice moves no cost, which stays on
that agent's owner by the rules above (:func:`partner_payers`).

``department_basis`` records the rule (:data:`DEPARTMENT_BASES`), so a read
can say which one placed each row.

:func:`stamp_traces` is shared by the trace sink (one trace) and the backfill
(a batch), so the two can never disagree.
"""

from __future__ import annotations

import uuid
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.models.chat import Conversation
from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember
from app.models.llm_trace import LLMTrace
from app.services import agent_carriers
from app.services.agent_ownership import accountable_owner, accountable_owners
from app.services.departments import DepartmentMap, load_department_map, resolve_user_departments

#: The rules that name a person, in the order they are tried.
PERSON_ATTRIBUTIONS: tuple[str, ...] = ("user", "assignment", "parent", "conversation", "agent_owner")
#: Why a trace is attributed to nobody.
RESIDUAL_ATTRIBUTIONS: tuple[str, ...] = ("system", "anonymous_web", "unknown")
RESIDUAL_NOTES: dict[str, str] = {
    "system": "the platform's own calls (memory, evaluation, background work): no agent, run or person behind them",
    "anonymous_web": "a conversation with no person behind it and no agent owner to fall back on",
    "unknown": "an agent, run or parent trace that no longer resolves to a person (deleted since)",
}

#: How far up a chain of parent traces a person is looked for.
_PARENT_DEPTH = 4

#: Which rule placed a trace's department (``llm_traces.department_basis``).
BASIS_PERSON = "person"
BASIS_AGENT = "agent_department"
BASIS_FLEET = "fleet_department"
BASIS_OWNER = "owner"
BASIS_CARRIER = "carrier"
DEPARTMENT_BASES: tuple[str, ...] = (BASIS_PERSON, BASIS_AGENT, BASIS_FLEET, BASIS_OWNER, BASIS_CARRIER)
DEPARTMENT_BASIS_NOTES: dict[str, str] = {
    BASIS_PERSON: "no agent with an accountable owner (General Assistant, built-in agent): the person who used it",
    BASIS_AGENT: "a built-in agent with no person acting: its cost department",
    BASIS_FLEET: "a built-in agent with no person acting: its home fleet's cost department",
    BASIS_OWNER: "the department of the agent's owner, whoever used the agent",
    BASIS_CARRIER: "the department of the person an administrator charges the agent or its fleet to",
}


@dataclass(frozen=True)
class TraceRefs:
    """What a trace names, as stored on ``llm_traces``."""

    user_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    assignment_run_id: uuid.UUID | None = None
    parent_trace_id: uuid.UUID | None = None
    conversation_id: uuid.UUID | None = None
    #: When it was used: its agent's owner is the one of that time. None: now.
    at: datetime | None = None


@dataclass(frozen=True)
class TraceStamp:
    attributed_user_id: uuid.UUID | None
    attribution: str
    #: Whether a department was resolved (``department_resolved_at`` is set): only once one exists.
    department_resolved: bool
    department_id: uuid.UUID | None
    agent_name_snapshot: str | None
    #: Which rule placed the department (:data:`DEPARTMENT_BASES`); None when nothing was resolved.
    department_basis: str | None = None


def _ids(values: Iterable[uuid.UUID | None]) -> list[uuid.UUID]:
    return sorted({value for value in values if value is not None}, key=str)


async def _people(
    db: AsyncSession, refs: Mapping[Hashable, TraceRefs], *, depth: int
) -> dict[Hashable, tuple[uuid.UUID | None, str]]:
    """``key -> (person, attribution)`` of every trace of *refs*."""
    runs: dict[uuid.UUID, uuid.UUID | None] = {}
    run_ids = _ids(r.assignment_run_id for r in refs.values() if r.user_id is None)
    if run_ids:
        rows = await db.execute(
            select(AssignmentRun.id, AssignmentRun.user_id, Assignment.user_id.label("owner_id"))
            .outerjoin(Assignment, Assignment.id == AssignmentRun.assignment_id)
            .where(AssignmentRun.id.in_(run_ids))
        )
        runs = {row.id: row.user_id or row.owner_id for row in rows.all()}

    parents: dict[Hashable, tuple[uuid.UUID | None, str]] = {}
    pending = {
        key: r.parent_trace_id
        for key, r in refs.items()
        if r.user_id is None and runs.get(r.assignment_run_id) is None and r.parent_trace_id is not None
    }
    if pending and depth > 0:
        rows = (
            await db.execute(
                select(
                    LLMTrace.id,
                    LLMTrace.attributed_user_id,
                    LLMTrace.attribution,
                    LLMTrace.user_id,
                    LLMTrace.agent_id,
                    LLMTrace.assignment_run_id,
                    LLMTrace.parent_trace_id,
                    LLMTrace.conversation_id,
                ).where(LLMTrace.id.in_(_ids(pending.values())))
            )
        ).all()
        stamped = {row.id: row.attributed_user_id for row in rows if row.attribution in PERSON_ATTRIBUTIONS}
        unstamped = {
            row.id: TraceRefs(
                row.user_id, row.agent_id, row.assignment_run_id, row.parent_trace_id, row.conversation_id
            )
            for row in rows
            if row.id not in stamped
        }
        resolved = await _people(db, unstamped, depth=depth - 1) if unstamped else {}
        for key, parent_id in pending.items():
            person = stamped.get(parent_id) or (resolved.get(parent_id) or (None, ""))[0]
            if person is not None:
                parents[key] = (person, "parent")

    conversations: dict[uuid.UUID, uuid.UUID | None] = {}
    conversation_ids = _ids(r.conversation_id for key, r in refs.items() if r.user_id is None and key not in parents)
    if conversation_ids:
        rows = await db.execute(
            select(Conversation.id, Conversation.user_id).where(Conversation.id.in_(conversation_ids))
        )
        conversations = {row.id: row.user_id for row in rows.all()}

    owners: dict[uuid.UUID, uuid.UUID | None] = {}
    agent_ids = _ids(r.agent_id for key, r in refs.items() if r.user_id is None and key not in parents)
    if agent_ids:
        rows = await db.execute(select(Agent.id, Agent.user_id).where(Agent.id.in_(agent_ids)))
        owners = {row.id: row.user_id for row in rows.all()}

    people: dict[Hashable, tuple[uuid.UUID | None, str]] = {}
    for key, r in refs.items():
        if r.user_id is not None:
            people[key] = (r.user_id, "user")
        elif runs.get(r.assignment_run_id) is not None:
            people[key] = (runs[r.assignment_run_id], "assignment")
        elif key in parents:
            people[key] = parents[key]
        elif conversations.get(r.conversation_id) is not None:
            people[key] = (conversations[r.conversation_id], "conversation")
        elif owners.get(r.agent_id) is not None:
            people[key] = (owners[r.agent_id], "agent_owner")
        elif r.agent_id or r.assignment_run_id or r.parent_trace_id:
            people[key] = (None, "unknown")
        elif r.conversation_id:
            people[key] = (None, "anonymous_web")
        else:
            people[key] = (None, "system")
    return people


async def attribute(
    db: AsyncSession, refs: Mapping[Hashable, TraceRefs]
) -> dict[Hashable, tuple[uuid.UUID | None, str]]:
    """``key -> (person, attribution)`` of every ref, by the rules above, without the department.

    The one entry point for another record that must name its person the way a
    trace does (the ROI ledger's run records, ``services/roi_ledger.py``).
    """
    if not refs:
        return {}
    return await _people(db, refs, depth=_PARENT_DEPTH)


async def stamp_traces(
    db: AsyncSession,
    refs: Mapping[Hashable, TraceRefs],
    *,
    mapping: DepartmentMap | None = None,
) -> dict[Hashable, TraceStamp]:
    """The attribution, department and agent name of every trace of *refs*, by its key."""
    if not refs:
        return {}
    mapping = mapping or await load_department_map(db)
    people = await _people(db, refs, depth=_PARENT_DEPTH)
    departments = await place_departments(db, refs, people, mapping)
    agent_ids = _ids(r.agent_id for r in refs.values())
    names: dict[uuid.UUID, str] = {}
    if agent_ids:
        names = {
            row.id: row.name
            for row in (await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))).all()
        }
    return {
        key: TraceStamp(
            attributed_user_id=people[key][0],
            attribution=people[key][1],
            department_resolved=mapping.configured,
            department_id=departments[key][0],
            agent_name_snapshot=names.get(r.agent_id) if r.agent_id is not None else None,
            department_basis=departments[key][1],
        )
        for key, r in refs.items()
    }


async def place_departments(
    db: AsyncSession,
    refs: Mapping[Hashable, TraceRefs],
    people: Mapping[Hashable, tuple[uuid.UUID | None, str]],
    mapping: DepartmentMap,
) -> dict[Hashable, tuple[uuid.UUID | None, str | None]]:
    """``key -> (department, basis)`` of every trace of *refs*, whose person and attribution are *people*.

    The department of the carrier of the trace's agent, else of its accountable
    owner, at the time of the trace; for a trace of neither, its person's or the one
    its agent serves (:func:`served_departments`). Shared by a new stamp and
    the backfill's re-resolution of a stamped trace, so both place a
    department by the same rule. ``(None, None)`` until a department exists,
    and for usage nobody is accountable for.
    """
    if not mapping.configured:
        return dict.fromkeys(refs, (None, None))
    agents = await trace_agents(db, refs)
    usage = {key: (agent_id, refs[key].at) for key, agent_id in agents.items()}
    carried = await agent_carriers.carriers(db, usage)
    owners = await accountable_owners(db, {key: used for key, used in usage.items() if key not in carried})
    ownerless = {key: r for key, r in refs.items() if key not in carried and owners.get(key) is None}
    charged = await partner_payers(db, ownerless) if ownerless else {}
    departments = await resolve_user_departments(
        db,
        _ids(
            [
                *carried.values(),
                *owners.values(),
                *(people[key][0] for key in ownerless),
                *(payer for _agent_id, payer in charged.values()),
            ]
        ),
        mapping,
    )
    placed = await served_departments(db, ownerless, people, mapping) if ownerless else {}
    paid = await _paid_departments(db, refs, charged, departments, mapping) if charged else {}
    answer: dict[Hashable, tuple[uuid.UUID | None, str | None]] = {}
    for key in refs:
        if key in carried:
            answer[key] = (departments.get(carried[key]), BASIS_CARRIER)
            continue
        owner = owners.get(key)
        if owner is not None:
            answer[key] = (departments.get(owner), BASIS_OWNER)
            continue
        if key in paid:
            answer[key] = paid[key]
            continue
        person = people[key][0]
        department_id, basis = placed.get(key, (None, BASIS_PERSON))
        if basis in (BASIS_PERSON, BASIS_OWNER):
            department_id = departments.get(person) if person is not None else None
        placed_without_person = basis in (BASIS_AGENT, BASIS_FLEET, BASIS_CARRIER)
        answer[key] = (department_id, basis if person is not None or placed_without_person else None)
    return answer


async def partner_payers(
    db: AsyncSession, refs: Mapping[Hashable, TraceRefs], *, depth: int = _PARENT_DEPTH
) -> dict[Hashable, tuple[uuid.UUID, uuid.UUID]]:
    """``key -> (agent, payer)`` of the traces of an A2A partner's task that acts as a chosen user (#7507).

    Choosing who an exposed agent acts as moves no cost: the run names the
    exposed agent's owner (``a2a.run_as.payer_context``), who keeps paying it
    and every hop of it. A task whose identity nobody chose is absent.
    """
    from app.a2a.run_as import recorded_payer

    runs: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID]] = {}
    run_ids = _ids(r.assignment_run_id for r in refs.values())
    if run_ids:
        rows = await db.execute(
            select(AssignmentRun.id, AssignmentRun.agent_id, AssignmentRun.trigger_context).where(
                AssignmentRun.id.in_(run_ids)
            )
        )
        for row in rows.all():
            payer = recorded_payer(row.trigger_context)
            if payer is not None and row.agent_id is not None:
                runs[row.id] = (row.agent_id, payer)
    answer = {key: runs[r.assignment_run_id] for key, r in refs.items() if r.assignment_run_id in runs}

    parent_ids = _ids(r.parent_trace_id for key, r in refs.items() if key not in answer)
    if parent_ids and depth > 0:
        rows = await db.execute(
            select(LLMTrace.id, LLMTrace.assignment_run_id, LLMTrace.parent_trace_id).where(LLMTrace.id.in_(parent_ids))
        )
        parent_refs: dict[Hashable, TraceRefs] = {
            row.id: TraceRefs(assignment_run_id=row.assignment_run_id, parent_trace_id=row.parent_trace_id)
            for row in rows.all()
        }
        parents = await partner_payers(db, parent_refs, depth=depth - 1) if parent_refs else {}
        for key, r in refs.items():
            if key not in answer and r.parent_trace_id in parents:
                answer[key] = parents[r.parent_trace_id]
    return answer


async def _paid_departments(
    db: AsyncSession,
    refs: Mapping[Hashable, TraceRefs],
    charged: Mapping[Hashable, tuple[uuid.UUID, uuid.UUID]],
    departments: Mapping[uuid.UUID, uuid.UUID | None],
    mapping: DepartmentMap,
) -> dict[Hashable, tuple[uuid.UUID | None, str]]:
    """``key -> (department, basis)`` of the traces *charged* names, as when the task acted as the payer:
    the exposed agent's carrier's, else its cost department, else the payer's own."""
    carried = await agent_carriers.carriers(
        db, {key: (agent, refs[key].at) for key, (agent, _payer) in charged.items()}
    )
    carrying = await resolve_user_departments(db, carried.values(), mapping) if carried else {}
    cost = await cost_departments(db, _ids(agent for agent, _payer in charged.values()))
    return {
        key: (carrying.get(carried[key]), BASIS_CARRIER)
        if key in carried
        else cost.get(agent, (departments.get(payer), BASIS_OWNER))
        for key, (agent, payer) in charged.items()
    }


async def trace_agents(
    db: AsyncSession, refs: Mapping[Hashable, TraceRefs], *, depth: int = _PARENT_DEPTH
) -> dict[Hashable, uuid.UUID]:
    """``key -> agent`` whose work each trace of *refs* is; a trace of no agent is absent.

    The agent the trace names (a consulted agent or a sub-agent is its own),
    else its run's, else its parent trace's, else its conversation's: a call
    made for an agent that does not name it is part of that agent's cost.
    """
    agents: dict[Hashable, uuid.UUID] = {key: r.agent_id for key, r in refs.items() if r.agent_id is not None}

    run_ids = _ids(r.assignment_run_id for key, r in refs.items() if key not in agents)
    if run_ids:
        rows = await db.execute(select(AssignmentRun.id, AssignmentRun.agent_id).where(AssignmentRun.id.in_(run_ids)))
        runs = {row.id: row.agent_id for row in rows.all()}
        for key, r in refs.items():
            if key not in agents and runs.get(r.assignment_run_id) is not None:
                agents[key] = runs[r.assignment_run_id]

    parent_ids = _ids(r.parent_trace_id for key, r in refs.items() if key not in agents)
    if parent_ids and depth > 0:
        rows = await db.execute(
            select(
                LLMTrace.id,
                LLMTrace.agent_id,
                LLMTrace.assignment_run_id,
                LLMTrace.parent_trace_id,
                LLMTrace.conversation_id,
            ).where(LLMTrace.id.in_(parent_ids))
        )
        parent_refs: dict[Hashable, TraceRefs] = {
            row.id: TraceRefs(None, row.agent_id, row.assignment_run_id, row.parent_trace_id, row.conversation_id)
            for row in rows.all()
        }
        parents = await trace_agents(db, parent_refs, depth=depth - 1)
        for key, r in refs.items():
            if key not in agents and r.parent_trace_id in parents:
                agents[key] = parents[r.parent_trace_id]

    conversation_ids = _ids(r.conversation_id for key, r in refs.items() if key not in agents)
    if conversation_ids:
        rows = await db.execute(
            select(Conversation.id, Conversation.agent_id).where(
                Conversation.id.in_(conversation_ids), Conversation.agent_id.is_not(None)
            )
        )
        conversations = {row.id: row.agent_id for row in rows.all()}
        for key, r in refs.items():
            if key not in agents and r.conversation_id in conversations:
                agents[key] = conversations[r.conversation_id]
    return agents


async def served_departments(
    db: AsyncSession,
    refs: Mapping[Hashable, TraceRefs],
    people: Mapping[Hashable, tuple[uuid.UUID | None, str]],
    mapping: DepartmentMap,
    *,
    depth: int = _PARENT_DEPTH,
) -> dict[Hashable, tuple[uuid.UUID | None, str]]:
    """``key -> (department, basis)`` of the traces of *refs* with no acting person behind them.

    Asked only for the traces of no carrier and no accountable owner (a
    built-in agent); the run or the parent it serves may have a carrier, whose
    department it then counts for. A
    trace absent from the answer counts for its person's department
    (:data:`BASIS_PERSON`). A trace present with :data:`BASIS_OWNER` and no
    department counts for its owner's: the caller resolves it.

    No acting person: an UNATTENDED run (no person triggered it and it acts as
    the owner of its assignment or agent - a per-person fan-out or a run-as
    identity acts for that person), a trace attributed to its agent's owner,
    or the child of such a trace (a sub-agent, a consult, a flow step: it
    inherits its parent's department while it counts for the same person). The
    parent is resolved from what it names, not from its stored stamp, so a
    re-attribution reads the same whatever order it walks the traces in.
    """
    runs: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID | None, bool]] = {}
    run_ids = _ids(r.assignment_run_id for r in refs.values())
    if run_ids:
        run_rows = await db.execute(
            select(
                AssignmentRun.id,
                AssignmentRun.agent_id,
                AssignmentRun.user_id,
                AssignmentRun.triggered_by_user_id,
                Assignment.user_id.label("assignment_owner"),
                Agent.user_id.label("agent_owner"),
            )
            .outerjoin(Assignment, Assignment.id == AssignmentRun.assignment_id)
            .outerjoin(Agent, Agent.id == AssignmentRun.agent_id)
            .where(AssignmentRun.id.in_(run_ids))
        )
        for row in run_rows.all():
            owners = {row.assignment_owner, row.agent_owner} - {None}
            acting = row.user_id or row.assignment_owner or row.agent_owner
            unattended = row.triggered_by_user_id is None and (acting is None or acting in owners)
            runs[row.id] = (row.agent_id, acting, unattended)

    parents: dict[uuid.UUID, tuple[uuid.UUID | None, tuple[uuid.UUID | None, str]]] = {}
    parent_ids = _ids(r.parent_trace_id for r in refs.values() if r.assignment_run_id not in runs)
    if parent_ids and depth > 0:
        rows = (
            await db.execute(
                select(
                    LLMTrace.id,
                    LLMTrace.user_id,
                    LLMTrace.agent_id,
                    LLMTrace.assignment_run_id,
                    LLMTrace.parent_trace_id,
                    LLMTrace.conversation_id,
                    LLMTrace.attributed_user_id,
                    LLMTrace.attribution,
                    LLMTrace.started_at,
                ).where(LLMTrace.id.in_(parent_ids), LLMTrace.attribution.is_not(None))
            )
        ).all()
        parent_refs: dict[Hashable, TraceRefs] = {
            row.id: TraceRefs(
                row.user_id,
                row.agent_id,
                row.assignment_run_id,
                row.parent_trace_id,
                row.conversation_id,
                row.started_at,
            )
            for row in rows
        }
        parent_people: dict[Hashable, tuple[uuid.UUID | None, str]] = {
            row.id: (row.attributed_user_id, row.attribution or "") for row in rows
        }
        resolved = await served_departments(db, parent_refs, parent_people, mapping, depth=depth - 1)
        parents = {row.id: (row.attributed_user_id, resolved[row.id]) for row in rows if row.id in resolved}

    serving: dict[Hashable, uuid.UUID] = {}
    placed: dict[Hashable, tuple[uuid.UUID | None, str]] = {}
    for key, r in refs.items():
        person, attribution = people[key]
        run = runs.get(r.assignment_run_id) if r.assignment_run_id is not None else None
        if run is not None:
            agent_id, acting, unattended = run
            if unattended and (person is None or person == acting):
                serving[key] = agent_id
            continue
        parent = parents.get(r.parent_trace_id) if r.parent_trace_id is not None else None
        if parent is not None and parent[0] == person:
            placed[key] = parent[1]
        elif attribution == "agent_owner" and r.agent_id is not None:
            serving[key] = r.agent_id
    if not serving:
        return placed

    carried = await agent_carriers.carriers(db, {key: (agent_id, refs[key].at) for key, agent_id in serving.items()})
    departments = await resolve_user_departments(db, carried.values(), mapping) if carried else {}
    cost = await cost_departments(db, _ids(serving.values()))
    for key, agent_id in serving.items():
        if key in carried:
            placed[key] = (departments.get(carried[key]), BASIS_CARRIER)
        else:
            placed[key] = cost.get(agent_id, (None, BASIS_OWNER))
    return placed


async def cost_departments(db: AsyncSession, agent_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, tuple[uuid.UUID, str]]:
    """``agent -> (cost department, basis)`` of the *agent_ids* it applies to (#6349, #6650).

    An agent's own, else its home fleet's. Only an agent with no accountable
    owner (a built-in one) has any: on every other agent the value stored is
    not applied, the owner's department stands. A carrier wins over it: the
    caller asks ``agent_carriers.carriers`` first. Shared by the trace stamp
    and the rollup's.
    """
    if not agent_ids:
        return {}
    rows = await db.execute(
        select(Agent.id, Agent.user_id, Agent.is_builtin, Agent.cost_department_id).where(Agent.id.in_(agent_ids))
    )
    own = {row.id: row.cost_department_id for row in rows.all() if accountable_owner(row) is None}
    if not own:
        return {}
    fleets = await db.execute(
        select(FleetMember.agent_id, Fleet.cost_department_id)
        .join(Fleet, Fleet.id == FleetMember.fleet_id)
        .where(
            FleetMember.agent_id.in_(sorted(own, key=str)),
            FleetMember.role == FLEET_ROLE_MEMBER,
            Fleet.cost_department_id.is_not(None),
        )
    )
    answer = {row.agent_id: (row.cost_department_id, BASIS_FLEET) for row in fleets.all()}
    answer.update({agent_id: (value, BASIS_AGENT) for agent_id, value in own.items() if value is not None})
    return answer
