"""``list_work_items`` stays fast on a large table, and names a statement timeout (#6487).

The agent listing (its tiers of visibility, the creators' narrowing, the text
search, the partner's run tree) is measured on :data:`ITEMS` rows spread over
several fleets, with hand-offs between people, connected fleets and handovers.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import and_, event, func, insert, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.a2a.partner_scope import PartnerPrincipal, partner_task_scope
from app.models.a2a import A2AContext, A2AExposure, A2ATask
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember
from app.models.user import User
from app.models.work_item import WorkItem
from app.models.workspace import Workspace
from app.services import work_item
from app.services.builtin_tools import build_work_item_tools
from app.services.builtin_tools.work_items import LISTING_TIMED_OUT
from app.services.company_managed_writes import CompanyManagedWriter, agent_writer
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

ITEMS = 60_000
FLEETS = 12
AGENTS_PER_FLEET = 8
PARTNER_TASKS = 400
RUNS_PER_TASK = 12
#: The platform's runs outside the partner's tree.
OTHER_RUNS = 60_000
BUDGET_SECONDS = 2.0
#: PostgreSQL's default ``jit_above_cost``: past it a listing pays JIT compilation.
JIT_ABOVE_COST = 100_000


@dataclass
class World:
    sessions: async_sessionmaker[AsyncSession]
    reader: uuid.UUID
    personal: uuid.UUID
    person: uuid.UUID
    partner: PartnerPrincipal
    needle: str


async def _seed(sessions: async_sessionmaker[AsyncSession], items: int, other_runs: int) -> World:
    async with sessions() as db:
        people = [
            User(id=uuid.uuid4(), email=f"p{i}@test.local", full_name=f"P{i}", hashed_password="x", role="user")
            for i in range(20)
        ]
        db.add_all(people)
        await db.flush()
        fleets: list[Fleet] = []
        agents: list[Agent] = []
        for f in range(FLEETS):
            owner = people[f % len(people)]
            workspace = Workspace(id=uuid.uuid4(), name=f"W{f}", slug=f"w{f}", user_id=owner.id)
            db.add(workspace)
            await db.flush()
            fleet = Fleet(id=uuid.uuid4(), name=f"F{f}", slug=f"f{f}", workspace_id=workspace.id, user_id=owner.id)
            db.add(fleet)
            fleets.append(fleet)
            await db.flush()
            for a in range(AGENTS_PER_FLEET):
                agent = Agent(
                    id=uuid.uuid4(),
                    name=f"A{f}-{a}",
                    slug=f"a{f}-{a}",
                    user_id=owner.id,
                    is_company_managed=a % 4 != 3,
                    coordination_access={"read": "self", "write": "self"} if a == 2 else None,
                )
                db.add(agent)
                agents.append(agent)
            await db.flush()
            db.add_all(
                FleetMember(id=uuid.uuid4(), fleet_id=fleet.id, agent_id=agent.id, role=FLEET_ROLE_MEMBER)
                for agent in agents[-AGENTS_PER_FLEET:]
            )
        reader = agents[0]
        for f in range(1, FLEETS, 3):
            db.add(FleetMember(id=uuid.uuid4(), fleet_id=fleets[f].id, target_fleet_id=fleets[0].id, role="connected"))
        for agent in agents[5::9]:
            agent.handover_agent_ids = [str(reader.id), str(agents[3].id)]
        exposure = A2AExposure(agent_id=reader.id, card_token=secrets.token_urlsafe(24), run_as_user_id=people[0].id)
        db.add(exposure)
        await db.flush()
        partner = PartnerPrincipal(exposure_id=exposure.id, client_id="partner-a")
        context = A2AContext(client_id=partner.client_id, responsible_agent_id=reader.id, exposure_id=exposure.id)
        db.add(context)
        await db.flush()
        # The partner's run tree: each task's run, then a chain of the runs it spawned.
        parents: list[uuid.UUID | None] = [None] * PARTNER_TASKS
        roots: list[uuid.UUID] = []
        for _depth in range(RUNS_PER_TASK):
            ids = [uuid.uuid4() for _ in range(PARTNER_TASKS)]
            await db.execute(
                insert(AssignmentRun),
                [
                    {"id": run, "agent_id": reader.id, "status": "completed", "parent_run_id": parent}
                    for run, parent in zip(ids, parents, strict=True)
                ],
            )
            roots = roots or ids
            parents = list(ids)
        # The platform's other runs: the tree is a small part of the history.
        await db.execute(
            text(
                """
                INSERT INTO assignment_runs
                SELECT copy.* FROM assignment_runs AS t, generate_series(1, CAST(:n AS int)) AS g,
                    LATERAL jsonb_populate_record(t, jsonb_build_object('id', gen_random_uuid(),
                        'parent_run_id', NULL, 'trigger_payload', jsonb_build_object('task', repeat(md5(g::text), 30))
                    )) AS copy
                WHERE t.id = :model
                """
            ),
            {"model": roots[0], "n": other_runs},
        )
        db.add_all(
            A2ATask(
                exposure_id=exposure.id,
                client_id=partner.client_id,
                run_id=run,
                message_id=uuid.uuid4().hex,
                inbound_parts=[],
                context_id=context.id,
            )
            for run in roots
        )
        await db.flush()
        needle = str(uuid.uuid4())
        await db.execute(
            text(
                """
                INSERT INTO work_items (id, user_id, is_company_managed, workspace_id, owner_agent_id,
                    created_by_agent_id, title, description, payload, status, priority, source, correlation_key,
                    needs_human, origin_run_id, last_activity_at, created_at, updated_at)
                SELECT gen_random_uuid(),
                    CASE WHEN g % 3 = 0 THEN (CAST(:people AS uuid[]))[1 + g % 20] END,
                    g % 5 <> 0,
                    CASE WHEN g % 4 <> 0 THEN (CAST(:workspaces AS uuid[]))[1 + g % CAST(:fleets AS int)] END,
                    CASE WHEN g % 7 < 2 THEN CAST(:reader AS uuid) WHEN g % 7 = 2 THEN CAST(:personal AS uuid)
                         ELSE (CAST(:agents AS uuid[]))[1 + (g * 7) % CAST(:n_agents AS int)] END,
                    (CAST(:agents AS uuid[]))[1 + g % CAST(:n_agents AS int)],
                    'Retest the case ' || md5(g::text) || ' after the fix ' || g,
                    repeat(md5(g::text) || ' ' || md5((g * 3)::text) || ' ', 20),
                    json_build_object('case', md5(g::text), 'note', repeat('x', 400)),
                    (ARRAY['done', 'done', 'done', 'cancelled', 'open', 'blocked'])[1 + g % 6],
                    'medium', 'agent',
                    'ctem:retest:' || md5((g / 2)::text)
                        || CASE WHEN g % CAST(:every AS int) = 0 THEN ':' || :needle ELSE '' END,
                    false,
                    CASE WHEN g % 10 = 0 THEN (CAST(:runs AS uuid[]))[1 + (g / 10) % CAST(:n_runs AS int)] END,
                    now() - g * interval '1 minute', now() - g * interval '1 minute', now() - g * interval '1 minute'
                FROM generate_series(1, CAST(:n AS int)) AS g
                """
            ),
            {
                "people": [p.id for p in people],
                "workspaces": [f.workspace_id for f in fleets],
                "fleets": FLEETS,
                "reader": reader.id,
                "personal": agents[3].id,
                "agents": [a.id for a in agents],
                "n_agents": len(agents),
                "needle": needle,
                "every": items // 10,
                "runs": parents,
                "n_runs": len(parents),
                "n": items,
            },
        )
        await db.commit()
        await db.execute(text("ANALYZE"))
        await db.commit()
    return World(sessions, reader.id, agents[3].id, people[0].id, partner, needle)


@pytest_asyncio.fixture
async def large() -> AsyncIterator[World]:
    async with scratch_database("wilist6487", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield await _seed(db.sessions, ITEMS, OTHER_RUNS)


@pytest_asyncio.fixture
async def small() -> AsyncIterator[World]:
    async with scratch_database("wilist6487s", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield await _seed(db.sessions, 200, 10)


@contextmanager
def _recorded(world: World) -> Iterator[list[tuple[str, Any]]]:
    seen: list[tuple[str, Any]] = []
    engine = world.sessions.kw["bind"].sync_engine

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> None:
        seen.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


CALLERS = ("company", "company for a person", "personal")


async def _list(world: World, caller: str = "company", **arguments: Any) -> str:
    managed = caller != "personal"
    tools = build_work_item_tools(
        AsyncSession(),
        "anonymous" if caller == "company" else str(world.person),
        str(world.reader if managed else world.personal),
        is_company_managed=managed,
        company_managed_agent=managed,
        acting_admin=managed,
    )[1]
    result = await tools.execute_tool(ToolCall(id="c", name="list_work_items", arguments=arguments))
    return str(result.content)


def _scope(world: World, in_partner_task: bool) -> Any:
    return partner_task_scope(principal=world.partner) if in_partner_task else nullcontext()


async def _plan(world: World, statement: str, parameters: Any) -> list[str]:
    async with world.sessions() as db:
        connection = await db.connection()
        rows = await connection.exec_driver_sql(f"EXPLAIN (ANALYZE, BUFFERS) {statement}", parameters)
        return [row[0] for row in rows]


@pytest.mark.asyncio
async def test_the_listing_is_priced_and_answered_like_a_small_read(large: World) -> None:
    """Every caller, in and out of a partner task, a search and a page: cheap to plan, under the budget."""
    problems: list[str] = []
    for caller in CALLERS:
        for in_partner_task in (False, True):
            for arguments in ({"query": large.needle}, {}):
                label = f"{caller}, partner task {in_partner_task}, {'search' if arguments else 'page'}"
                took: list[float] = []
                with _scope(large, in_partner_task), _recorded(large) as seen:
                    for _attempt in range(3):
                        began = time.perf_counter()
                        answer = await _list(large, caller, scope="all", compact=True, **arguments)
                        took.append(time.perf_counter() - began)
                assert "Sorted created_desc" in answer, (label, answer)
                if min(took) >= BUDGET_SECONDS:
                    problems.append(f"{label}: {min(took):.2f} s")
                # The partner's run tree is read with JIT off, on its own.
                listings = {sql: values for sql, values in seen if "FROM work_items" in sql and "RECURSIVE" not in sql}
                assert listings, label
                for sql, values in listings.items():
                    plan = await _plan(large, sql, values)
                    cost = re.search(r"cost=[\d.]+\.\.([\d.]+)", plan[0])
                    assert cost is not None, plan[0]
                    if float(cost.group(1)) >= JIT_ABOVE_COST:
                        tail = " | ".join(line.strip() for line in plan[-8:])
                        problems.append(f"{label}: cost {cost.group(1)}, fastest {min(took):.2f} s: {tail}")
    for in_partner_task in (False, True):
        with _scope(large, in_partner_task):
            answers = await asyncio.gather(
                *(_list(large, query=large.needle, scope="all", compact=True) for _ in range(6))
            )
        assert all("Sorted created_desc" in answer for answer in answers), answers
    assert not problems, "\n".join(problems)


@pytest.mark.asyncio
async def test_the_handed_off_items_are_those_each_grant_admits(small: World) -> None:
    """The grants read once per statement admit exactly the items they admit one by one."""
    for agent_id in (small.reader, small.personal):
        writer = CompanyManagedWriter(may_write=False, allowed="admins", agent_id=agent_id)
        one_by_one = and_(
            WorkItem.owner_agent_id == agent_id,
            WorkItem.user_id.is_not(None),
            or_(
                work_item._creator_may_open_agent(WorkItem.user_id, agent_id),
                work_item._fleets_connected(WorkItem.created_by_agent_id, agent_id),
                work_item._creator_hands_over_to(WorkItem.created_by_agent_id, agent_id),
            ),
        )
        async with small.sessions() as db:
            expected = set((await db.execute(select(WorkItem.id).where(one_by_one))).scalars())
            admitted = set((await db.execute(select(WorkItem.id).where(work_item._handed_to_clause(writer)))).scalars())
            owned = await db.scalar(
                select(func.count())
                .select_from(WorkItem)
                .where(WorkItem.owner_agent_id == agent_id, WorkItem.user_id.is_not(None))
            )
        assert admitted == expected
        assert expected, agent_id
        if agent_id == small.personal:
            assert owned is not None and len(expected) < owned


@pytest.mark.asyncio
async def test_the_items_a_creator_filed_in_its_home_fleet_reach_their_owner(small: World) -> None:
    """The (workspace, creator) pairs read once per statement admit what the per-item check admits (#12120)."""
    filed_by_its_creator = (
        select(Fleet.id)
        .join(FleetMember, FleetMember.fleet_id == Fleet.id)
        .join(Agent, Agent.id == FleetMember.agent_id)
        .where(
            Fleet.workspace_id == WorkItem.workspace_id,
            Fleet.is_archived.is_(False),
            FleetMember.agent_id == WorkItem.created_by_agent_id,
            FleetMember.role == FLEET_ROLE_MEMBER,
            Agent.is_company_managed.is_(True),
        )
        .exists()
    )
    through_the_creator = 0
    async with small.sessions() as db:

        async def ids(clause: Any) -> set[uuid.UUID]:
            return set((await db.execute(select(WorkItem.id).where(clause))).scalars())

        # An archived fleet grants nothing.
        archived = await db.scalar(select(Fleet).where(Fleet.slug == "f5"))
        assert archived is not None
        archived.is_archived = True
        await db.flush()
        for agent_id in (await db.execute(select(Agent.id))).scalars().all():
            writer = agent_writer(is_company_managed=True, agent_id=agent_id)
            home = (
                select(Fleet.workspace_id)
                .join(FleetMember, FleetMember.fleet_id == Fleet.id)
                .where(
                    FleetMember.agent_id == agent_id,
                    FleetMember.role == FLEET_ROLE_MEMBER,
                    Fleet.is_archived.is_(False),
                )
            )
            assignee = or_(WorkItem.owner_agent_id == agent_id, WorkItem.claimed_by_agent_id == agent_id)
            filed = and_(WorkItem.is_company_managed.is_(True), WorkItem.workspace_id.is_not(None))
            in_its_home = and_(
                filed, WorkItem.workspace_id.in_(home), or_(assignee, WorkItem.created_by_agent_id == agent_id)
            )
            handed = and_(filed, assignee, filed_by_its_creator)

            by_home, by_creator = await ids(in_its_home), await ids(handed)
            assert await ids(work_item._owner_agent_clause(writer)) == by_home | by_creator
            for path in (work_item._visible_clause, work_item._writable_clause):
                assert by_creator <= await ids(path(None, [], writer))
            through_the_creator += len(by_creator - by_home)
    assert through_the_creator


@pytest.mark.asyncio
async def test_a_statement_timeout_is_named_with_how_to_narrow(small: World) -> None:
    async with small.sessions() as holder:
        name = await holder.scalar(text("SELECT current_database()"))
        await holder.execute(text(f"ALTER DATABASE \"{name}\" SET statement_timeout = '300ms'"))
        await holder.commit()
        await small.sessions.kw["bind"].dispose()
        # Any read of the table now waits until the server cancels it.
        await holder.execute(text("LOCK TABLE work_items IN ACCESS EXCLUSIVE MODE"))
        for in_partner_task in (False, True):
            with _scope(small, in_partner_task):
                assert await _list(small, query="x", scope="all") == LISTING_TIMED_OUT
        assert await _list(small, scope="all", group_by="status") == LISTING_TIMED_OUT
