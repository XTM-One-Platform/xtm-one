"""The owner of an agent carries its whole cost, whoever uses it (#6650), against PostgreSQL.

The quota (``quota.quota_payer``) counts for the person who starts the run, or
the owner when nobody does (#7490); the department of the cost
(``tracing/attribution.py``) is the owner's on every path. Synthetic
tenant of ``test_analytics_cost_department_postgres``: an owner of the Office
department, people of two others.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from app.models.agent import Agent
from app.models.agent_tombstone import AgentTombstone
from app.models.assignment import AssignmentRun
from app.models.audit_log import AuditLog
from app.models.chat import Conversation
from app.models.llm_trace import LLMTrace
from app.models.user import User
from app.models.user_deactivation import UserDeactivation
from app.services.agent_ownership import OwnerChange, owner_at, settle_changes
from app.services.quota import quota_payer
from app.services.run_origin import queued_origin, with_origin, with_origin_record
from app.services.tracing.attribution import BASIS_OWNER, BASIS_PERSON
from tests.test_analytics_cost_department_postgres import (
    Tenant,
    _by_label,
    _call,
    _flush,
    _rollup,
    _rollup_row,
    _tenant,
    _trace,
    _walk,
)

_T0 = datetime(2026, 6, 1, tzinfo=UTC)
_A, _B, _C = (uuid.UUID(int=value) for value in (1, 2, 3))


def test_the_owner_at_a_time_is_whom_the_next_change_took_the_agent_from() -> None:
    changes = settle_changes(
        _C, [OwnerChange(_T0 + timedelta(days=2), _B, _C), OwnerChange(_T0 + timedelta(days=1), _A, _B)]
    )
    assert owner_at(_C, changes, _T0) == _A
    assert owner_at(_C, changes, _T0 + timedelta(days=1)) == _B
    assert owner_at(_C, changes, _T0 + timedelta(days=3)) == _C
    assert owner_at(_C, [], _T0) == _C


@pytest.mark.parametrize(("current", "after"), [(_A, _A), (_B, _B)], ids=["given back", "kept by the successor"])
def test_a_reactivation_counts_only_when_it_gave_the_agent_back(current: uuid.UUID, after: uuid.UUID) -> None:
    changes = settle_changes(
        current,
        [
            OwnerChange(_T0 + timedelta(days=1), _A, _B),
            OwnerChange(_T0 + timedelta(days=5), _B, _A, presumed=True),
        ],
    )
    assert owner_at(current, changes, _T0) == _A
    assert owner_at(current, changes, _T0 + timedelta(days=3)) == _B
    assert owner_at(current, changes, _T0 + timedelta(days=6)) == after


@dataclass
class People:
    legal: User
    finance: User
    #: Resolves to no department.
    nowhere: User


async def _people(tenant: Tenant) -> People:
    async with tenant.sessions() as session:
        people = [
            User(
                email=f"{key}@example.test",
                hashed_password="x",
                full_name=key,
                is_active=True,
                role="user",
                directory_department=department,
            )
            for key, department in (("legal", "Legal"), ("finance", "Finance"), ("nowhere", None))
        ]
        session.add_all(people)
        await session.commit()
    return People(*people)


async def _agent(tenant: Tenant, owner: User, **values: Any) -> Agent:
    async with tenant.sessions() as session:
        agent = Agent(name="Shared desk", user_id=owner.id, **values)
        session.add(agent)
        await session.commit()
    return agent


def _placed(row: LLMTrace) -> tuple[uuid.UUID | None, str | None]:
    return row.department_id, row.department_basis


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_company_managed_agent_used_by_three_departments_counts_in_one() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        # A cost department stored on an agent that has an owner is not applied.
        agent = await _agent(
            tenant, tenant.owner, is_company_managed=True, cost_department_id=tenant.departments["Legal"]
        )
        users = (tenant.owner, people.legal, people.finance)
        now = datetime.now(UTC) - timedelta(minutes=5)
        rows = await _flush(
            tenant, *(_trace(now, source="agent-chat", agent_id=agent.id, user_id=user.id) for user in users)
        )
        assert {_placed(row) for row in rows.values()} == {(tenant.departments["Office"], BASIS_OWNER)}
        # Who used it stays readable.
        assert {row.attributed_user_id for row in rows.values()} == {user.id for user in users}
        result = await _call(tenant.admin, metric="traces", group_by="department", period="7d")
        assert _by_label(result) == {"Office": 3}
        assert result["totals"]["trace_count"] == 3


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_quota_follows_who_started_the_run_and_the_department_the_owner() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        agent = await _agent(tenant, tenant.owner, is_company_managed=True)
        now = datetime.now(UTC) - timedelta(minutes=5)
        plain_assignment_run = tenant.runs["plain"][0]
        async with tenant.sessions() as session:
            assignment_id = (
                await session.execute(
                    select(AssignmentRun.assignment_id).where(AssignmentRun.id == plain_assignment_run)
                )
            ).scalar_one()
            by_colleague = AssignmentRun(
                assignment_id=assignment_id,
                agent_id=agent.id,
                user_id=people.legal.id,
                triggered_by_user_id=people.legal.id,
            )
            scheduled = AssignmentRun(assignment_id=assignment_id, agent_id=agent.id, user_id=tenant.owner.id)
            widget = Conversation(user_id=None, agent_id=agent.id, channel="web")
            session.add_all([by_colleague, scheduled, widget])
            await session.commit()
        # The acting identity the quota gate reads, who started the run (None: nobody), whose quota it
        # counts on, and the trace the same use writes.
        colleague, owner = people.legal.id, tenant.owner.id
        paths: dict[str, tuple[Any, uuid.UUID | None, uuid.UUID, dict[str, Any]]] = {
            "chat, extension": (colleague, colleague, colleague, {"user_id": colleague}),
            "assignment by hand": (
                colleague,
                colleague,
                colleague,
                {"assignment_run_id": by_colleague.id, "source": "assignment"},
            ),
            "scheduled assignment": (
                people.finance.id,
                None,
                owner,
                {"assignment_run_id": scheduled.id, "source": "assignment"},
            ),
            "webhook": (None, None, owner, {}),
            "channel": ("anonymous", None, owner, {"conversation_id": widget.id}),
        }
        for name, (acting, started_by, payer, refs) in paths.items():
            trace = _trace(now, **{"source": "agent-chat", "agent_id": agent.id, **refs})
            row = (await _flush(tenant, trace))[trace.id]
            origin = queued_origin(with_origin_record({}, started_by))
            async with tenant.sessions() as session:
                with with_origin(origin):
                    assert str(await quota_payer(session, agent, acting)) == str(payer), name
            assert _placed(row) == (tenant.departments["Office"], BASIS_OWNER), name


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_consulted_agent_counts_for_its_owner_and_an_unnamed_call_for_the_agent_it_serves() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        asked = await _agent(tenant, tenant.owner)
        consulted = await _agent(tenant, people.finance)
        now = datetime.now(UTC) - timedelta(minutes=5)
        parent = _trace(now, source="agent-chat", agent_id=asked.id, user_id=people.legal.id)
        await _flush(tenant, parent)
        delegated = _trace(now, source="agent-chat", agent_id=consulted.id, parent_trace_id=parent.id)
        unnamed = _trace(now, source="agent-chat", parent_trace_id=parent.id)
        # A built-in agent consulted keeps the rule of the person who uses it.
        builtin = _trace(now, source="agent-chat", agent_id=tenant.agents["legal"], parent_trace_id=parent.id)
        rows = await _flush(tenant, delegated, unnamed, builtin)
        assert _placed(rows[delegated.id]) == (tenant.departments["Finance"], BASIS_OWNER)
        assert _placed(rows[unnamed.id]) == (tenant.departments["Office"], BASIS_OWNER)
        assert _placed(rows[builtin.id]) == (tenant.departments["Legal"], BASIS_PERSON)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_an_owner_with_no_department_reads_unassigned_and_the_general_assistant_the_person() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        agent = await _agent(tenant, people.nowhere)
        now = datetime.now(UTC) - timedelta(minutes=5)
        owned = _trace(now, source="agent-chat", agent_id=agent.id, user_id=people.legal.id)
        assistant = _trace(now, source="general-chat", user_id=people.legal.id)
        rows = await _flush(tenant, owned, assistant)
        assert _placed(rows[owned.id]) == (None, BASIS_OWNER)
        assert _placed(rows[assistant.id]) == (tenant.departments["Legal"], BASIS_PERSON)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["transfer", "deactivation"])
async def test_a_transfer_then_a_reattribution_leaves_the_past_with_the_former_owner(how: str) -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        agent = await _agent(tenant, people.legal)
        moved_at = datetime.now(UTC) - timedelta(days=5)
        purged_day = date.today() - timedelta(days=30)
        before = _trace(moved_at - timedelta(days=1), source="agent-chat", agent_id=agent.id, user_id=tenant.owner.id)
        after = _trace(moved_at + timedelta(days=1), source="agent-chat", agent_id=agent.id, user_id=tenant.owner.id)
        await _flush(tenant, before, after)
        async with tenant.sessions() as session:
            await session.execute(update(Agent).where(Agent.id == agent.id).values(user_id=people.finance.id))
            if how == "transfer":
                session.add(
                    AuditLog(
                        user_id=tenant.admin.id,
                        user_email=tenant.admin.email,
                        action="transfer_ownership",
                        entity_type="agent",
                        entity_id=agent.id,
                        summary="moved",
                        details={"old_owner_id": str(people.legal.id), "new_owner_id": str(people.finance.id)},
                        created_at=moved_at,
                    )
                )
            else:
                session.add(
                    UserDeactivation(
                        user_id=people.legal.id,
                        source="admin",
                        actor_label="Admin",
                        successor_user_id=people.finance.id,
                        snapshot={"transfers": [{"table": "agents", "id": str(agent.id), "assignments": []}]},
                        deactivated_at=moved_at,
                    )
                )
            # A day whose traces are purged: its rollup row alone answers.
            session.add(
                _rollup_row(
                    tenant,
                    purged_day,
                    agent_id=agent.id,
                    user_id=tenant.owner.id,
                    source="agent-chat",
                    attribution="user",
                    department_basis=BASIS_PERSON,
                    trace_count=1,
                )
            )
            await session.commit()
        await _walk(tenant, rewrite=True)
        async with tenant.sessions() as session:
            rows = {row.id: row for row in (await session.execute(select(LLMTrace))).scalars()}
        assert _placed(rows[before.id]) == (tenant.departments["Legal"], BASIS_OWNER)
        assert _placed(rows[after.id]) == (tenant.departments["Finance"], BASIS_OWNER)
        [purged] = await _rollup(tenant, purged_day)
        assert (purged.department_id, purged.department_basis) == (tenant.departments["Legal"], BASIS_OWNER)
        assert purged.attributed_user_id == tenant.owner.id


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_deleted_agent_counts_for_its_last_owner() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        gone = uuid.uuid4()
        async with tenant.sessions() as session:
            session.add(AgentTombstone(agent_id=gone, name="Old desk", user_id=people.finance.id))
            await session.commit()
        trace = _trace(
            datetime.now(UTC) - timedelta(minutes=5), source="agent-chat", agent_id=gone, user_id=people.legal.id
        )
        row = (await _flush(tenant, trace))[trace.id]
        assert _placed(row) == (tenant.departments["Finance"], BASIS_OWNER)


async def _transfer(tenant: Tenant, agent: Agent, old: User, new: User, at: datetime) -> None:
    async with tenant.sessions() as session:
        await session.execute(update(Agent).where(Agent.id == agent.id).values(user_id=new.id))
        session.add(
            AuditLog(
                user_id=tenant.admin.id,
                user_email=tenant.admin.email,
                action="transfer_ownership",
                entity_type="agent",
                entity_id=agent.id,
                summary="moved",
                details={"old_owner_id": str(old.id), "new_owner_id": str(new.id)},
                created_at=at,
            )
        )
        await session.commit()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("period", ["7d", "30d"], ids=["live traces", "rollup and live"])
async def test_the_owner_dimension_and_the_owners_view_follow_the_owner_of_the_day(period: str) -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        agent = await _agent(tenant, people.legal, is_company_managed=True)
        gone = uuid.uuid4()
        async with tenant.sessions() as session:
            session.add(AgentTombstone(agent_id=gone, name="Old desk", user_id=people.finance.id))
            await session.commit()
        moved_at = datetime.now(UTC) - timedelta(days=3)
        used = {"agent_id": agent.id, "user_id": tenant.owner.id, "source": "agent-chat"}
        await _flush(
            tenant,
            _trace(moved_at - timedelta(days=2), **used),
            _trace(moved_at - timedelta(days=1), **used),
            _trace(moved_at + timedelta(days=1), **used),
            _trace(moved_at, source="agent-chat", agent_id=gone, user_id=tenant.owner.id),
            # Nobody is accountable: a built-in agent and the General Assistant.
            _trace(moved_at, source="agent-chat", agent_id=tenant.agents["legal"], user_id=tenant.owner.id),
            _trace(moved_at, source="general-chat", user_id=people.legal.id),
        )
        await _transfer(tenant, agent, people.legal, people.finance, moved_at)
        rolled = 0
        if period == "30d":
            async with tenant.sessions() as session:
                session.add(
                    _rollup_row(tenant, date.today() - timedelta(days=20), attribution="user", trace_count=4, **used)
                )
                await session.commit()
            rolled = 4

        result = await _call(tenant.admin, metric="traces", group_by="owner", period=period)
        by_owner = {row["dimension_id"]: row["value"] for row in result["rows"]}
        assert by_owner == {str(people.legal.id): 2 + rolled, str(people.finance.id): 2, None: 2}
        assert result["totals"]["trace_count"] == sum(by_owner.values())
        assert people.legal.email in _by_label(result)
        # Who used it is the user dimension, unchanged.
        by_user = await _call(tenant.admin, metric="traces", group_by="user", period=period)
        assert _by_label(by_user) == {tenant.owner.email: 5 + rolled, people.legal.email: 1}

        # An owner who is no administrator: the agents they owned, whoever used them, and their own usage.
        mine = await _call(people.finance, metric="traces", group_by="user", period=period)
        assert _by_label(mine) == {tenant.owner.email: 2}
        assert "agents you own" in mine["scope_note"]
        former = await _call(people.legal, metric="traces", group_by="agent", period=period)
        assert former["totals"]["trace_count"] == 3 + rolled
        own = await _call(people.legal, metric="traces", user_ids=[people.legal.email], period=period)
        assert own["totals"]["trace_count"] == 1
        # Somebody who owns nothing and used nothing sees none of it.
        nobody = await _call(people.nowhere, metric="traces", period=period)
        assert nobody["totals"]["trace_count"] == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_cost_of_an_owned_agent_and_its_unpriced_traces_reach_its_owner() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        agent = await _agent(tenant, people.finance)
        now = datetime.now(UTC) - timedelta(minutes=5)
        await _flush(tenant, _trace(now, source="agent-chat", agent_id=agent.id, user_id=people.legal.id, model="m"))
        result = await _call(people.finance, metric="cost", group_by="agent", split_by="owner", period="7d")
        [row] = result["rows"]
        assert (row["bucket"], row["dimension"]) == ("Shared desk", people.finance.email)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_cost_department_is_applied_to_a_fleet_with_a_built_in_member_only() -> None:
    from app.models.fleet import Fleet, FleetMember
    from app.services.agent_ownership import fleets_with_cost_department

    async with _tenant() as tenant, tenant.sessions() as session:
        fleet = (await session.execute(select(Fleet))).scalar_one()
        assert await fleets_with_cost_department(session, [fleet.id]) == {fleet.id}
        await session.execute(
            update(FleetMember).where(FleetMember.fleet_id == fleet.id).values(agent_id=tenant.agents["plain"])
        )
        assert await fleets_with_cost_department(session, [fleet.id]) == set()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_audit_purge_keeps_the_owner_transfers_of_agents() -> None:
    from app.services.audit_retention import purge_expired_audit_logs

    async with _tenant() as tenant:
        async with tenant.sessions() as session:
            for action, entity_type in (
                ("transfer_ownership", "agent"),
                ("transfer_ownership", "fleet"),
                ("update", "agent"),
            ):
                session.add(
                    AuditLog(
                        user_id=tenant.admin.id,
                        user_email=tenant.admin.email,
                        action=action,
                        entity_type=entity_type,
                        entity_id=uuid.uuid4(),
                        summary="old",
                        created_at=datetime.now(UTC) - timedelta(days=400),
                    )
                )
            await session.commit()
        async with tenant.sessions() as session:
            assert await purge_expired_audit_logs(session, 90) == 2
            kept = (await session.execute(select(AuditLog.action, AuditLog.entity_type))).all()
        assert [tuple(row) for row in kept] == [("transfer_ownership", "agent")]
