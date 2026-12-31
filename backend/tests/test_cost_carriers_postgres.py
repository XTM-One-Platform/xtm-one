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

"""The carrier of an agent or a fleet carries its cost (#6669), its quota only when chosen (#7490), against PostgreSQL.

Synthetic tenant of ``test_analytics_cost_department_postgres``: an owner of
the Office department, a built-in ``finance`` agent in a fleet, a built-in
``legal`` one with a cost department, a ``plain`` one. The payer of the quota
(``quota.quota_payer``) and the department of the trace are asserted together
on each path.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text, update

from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.chat import Conversation
from app.models.fleet import FleetMember
from app.models.llm_trace import LLMTrace
from app.models.user import User
from app.services import agent_carriers
from app.services.quota import quota_payer
from app.services.run_origin import queued_origin, with_origin, with_origin_record
from app.services.tracing.attribution import BASIS_AGENT, BASIS_CARRIER, BASIS_OWNER, BASIS_PERSON
from tests.test_agent_owner_accountability_postgres import People, _agent, _people, _placed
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

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _charge(
    tenant: Tenant,
    kind: str,
    entity_id: uuid.UUID,
    person: User | None,
    since: date | None = None,
    *,
    quota: bool = False,
) -> dict[str, Any]:
    async with tenant.sessions() as session:
        view = await agent_carriers.set_carrier(
            session,
            kind=kind,
            entity_id=entity_id,
            user_id=person.id if person is not None else None,
            admin=tenant.admin,
            since=since,
            carries_quota=quota,
        )
        await session.commit()
        return view


async def _fleet_of(tenant: Tenant, agent_id: uuid.UUID) -> uuid.UUID:
    async with tenant.sessions() as session:
        found = await session.execute(select(FleetMember.fleet_id).where(FleetMember.agent_id == agent_id))
        fleet_id: uuid.UUID = found.scalar_one()
        return fleet_id


async def _payer(tenant: Tenant, agent_id: uuid.UUID, acting: Any, *, started_by: uuid.UUID | None = None) -> str:
    async with tenant.sessions() as session:
        agent = await session.get(Agent, agent_id)
        with with_origin(queued_origin(with_origin_record({}, started_by))):
            return str(await quota_payer(session, agent, acting))


async def _carrier(tenant: Tenant, agent_id: uuid.UUID) -> uuid.UUID | None:
    async with tenant.sessions() as session:
        return (await agent_carriers.carriers(session, {agent_id: (agent_id, None)})).get(agent_id)


async def _paid_by(tenant: Tenant, person: User) -> dict[uuid.UUID, str]:
    async with tenant.sessions() as session:
        return await agent_carriers.paid_agents(session, person.id)


@pytest.mark.parametrize("quota", [False, True], ids=["cost alone", "cost and quota"])
@pytest.mark.parametrize("builtin", [False, True], ids=["owned agent", "built-in agent"])
async def test_every_path_counts_the_cost_for_the_carrier_and_the_quota_for_who_started_it(
    builtin: bool, quota: bool
) -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        agent = await _agent(tenant, tenant.owner, is_builtin=builtin)
        await _charge(tenant, "agent", agent.id, people.finance, quota=quota)
        async with tenant.sessions() as session:
            assignment_id = (
                await session.execute(
                    select(AssignmentRun.assignment_id).where(AssignmentRun.id == tenant.runs["plain"][0])
                )
            ).scalar_one()
            by_hand = AssignmentRun(
                assignment_id=assignment_id,
                agent_id=agent.id,
                user_id=people.legal.id,
                triggered_by_user_id=people.legal.id,
            )
            # A schedule, a webhook, an integration event, a work item or a platform event: nobody triggered it.
            unattended = AssignmentRun(assignment_id=assignment_id, agent_id=agent.id, user_id=tenant.owner.id)
            widget = Conversation(user_id=None, agent_id=agent.id, channel="web")
            session.add_all([by_hand, unattended, widget])
            await session.commit()
        now = datetime.now(UTC)
        asking = _trace(now, source="agent-chat", agent_id=tenant.agents["plain"], user_id=people.legal.id)
        await _flush(tenant, asking)
        # The acting identity the quota gate reads, and the trace the same use writes.
        paths: dict[str, tuple[Any, dict[str, Any]]] = {
            "web chat": (people.legal.id, {"user_id": people.legal.id}),
            "extension": (people.legal.id, {"user_id": people.legal.id, "source": "general-chat"}),
            "A2A": (tenant.owner.id, {"user_id": tenant.owner.id}),
            # Teams, Outlook, WhatsApp: the turn runs as the account's owner.
            "agent account": (str(tenant.admin.id), {"user_id": tenant.admin.id}),
            "assignment by hand": (people.legal.id, {"assignment_run_id": by_hand.id, "source": "assignment"}),
            "unattended assignment": (tenant.owner.id, {"assignment_run_id": unattended.id, "source": "assignment"}),
            "consult, delegation, background task": (people.legal.id, {"parent_trace_id": asking.id}),
            "webhook, channel bot": (None, {}),
            "public chat": ("anonymous", {"conversation_id": widget.id}),
        }
        placed: dict[uuid.UUID, str] = {}
        for name, (acting, refs) in paths.items():
            trace = _trace(now, **{"source": "agent-chat", "agent_id": agent.id, **refs})
            row = (await _flush(tenant, trace))[trace.id]
            # The colleague pays what they started, option on or off. The rest is the owner's (a built-in
            # agent has no owner: whom it acts as, or nobody), or the carrier's with the option.
            started_by = people.legal.id if acting == people.legal.id else None
            otherwise = people.finance.id if quota else acting if builtin else tenant.owner.id
            assert await _payer(tenant, agent.id, acting, started_by=started_by) == str(started_by or otherwise), name
            assert _placed(row) == (tenant.departments["Finance"], BASIS_CARRIER), name
            placed[trace.id] = name
        # A sub-call that names no agent is part of the cost of the agent it serves.
        served = next(trace_id for trace_id, name in placed.items() if name == "web chat")
        unnamed = _trace(now, source="agent-chat", parent_trace_id=served)
        assert _placed((await _flush(tenant, unnamed))[unnamed.id]) == (tenant.departments["Finance"], BASIS_CARRIER)

        # The total reconciles: every row in one department, the asking agent still its owner's.
        result = await _call(tenant.admin, metric="traces", group_by="department", period="7d")
        assert _by_label(result) == {"Finance": len(paths) + 1, "Office": 1}
        assert result["totals"]["trace_count"] == len(paths) + 2
        # Who used it and who owns it do not change.
        async with tenant.sessions() as session:
            assert (await session.get(Agent, agent.id)).user_id == tenant.owner.id


async def test_the_agent_s_carrier_wins_over_its_fleet_s_then_the_owner_and_no_quota_follows() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        agent_id = tenant.agents["finance"]
        fleet_id = await _fleet_of(tenant, agent_id)
        assert await _carrier(tenant, agent_id) is None
        await _charge(tenant, "fleet", fleet_id, people.legal)
        assert await _carrier(tenant, agent_id) == people.legal.id
        await _charge(tenant, "agent", agent_id, people.finance)
        assert await _carrier(tenant, agent_id) == people.finance.id
        # Cleared on the agent: its fleet's again; cleared there too: as before any carrier.
        await _charge(tenant, "agent", agent_id, None)
        assert await _carrier(tenant, agent_id) == people.legal.id
        await _charge(tenant, "fleet", fleet_id, None)
        assert await _carrier(tenant, agent_id) is None
        # An agent carried by someone else still counts on its owner's quota, and on their notices.
        plain = tenant.agents["plain"]
        await _charge(tenant, "agent", plain, people.legal)
        assert await _payer(tenant, plain, people.nowhere.id) == str(tenant.owner.id)
        assert plain in await _paid_by(tenant, tenant.owner)
        assert await _paid_by(tenant, people.legal) == {}


async def test_the_quota_option_moves_the_runs_nobody_starts_and_the_agent_s_choice_wins_over_its_fleet_s() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        agent_id = tenant.agents["finance"]
        fleet_id = await _fleet_of(tenant, agent_id)
        async with tenant.sessions() as session:
            await session.execute(update(Agent).where(Agent.id == agent_id).values(is_builtin=False))
            await session.commit()
        owner = str(tenant.owner.id)

        view = await _charge(tenant, "fleet", fleet_id, people.legal, quota=True)
        assert view["carrier"]["quota"] is True
        assert await _payer(tenant, agent_id, tenant.owner.id) == str(people.legal.id)
        assert agent_id in await _paid_by(tenant, people.legal)
        assert agent_id not in await _paid_by(tenant, tenant.owner)
        # The agent's own choice decides alone: charged for the cost only, the quota is its owner's again.
        view = await _charge(tenant, "agent", agent_id, people.finance)
        assert view["carrier"]["quota"] is False and view["payer"]["quota"] is False
        assert await _payer(tenant, agent_id, tenant.owner.id) == owner
        assert await _paid_by(tenant, people.legal) == await _paid_by(tenant, people.finance) == {}
        assert agent_id in await _paid_by(tenant, tenant.owner)
        # Moved later, the person is still the one charged since the first day.
        since = view["carrier"]["since"]
        view = await _charge(tenant, "agent", agent_id, people.finance, quota=True)
        assert view["carrier"]["since"] == since and view["payer"]["quota"] is True
        assert await _payer(tenant, agent_id, tenant.owner.id) == str(people.finance.id)
        assert set(await _paid_by(tenant, people.finance)) == {agent_id}
        # Deactivated, they carry neither: the owner does.
        async with tenant.sessions() as session:
            away = {"is_active": False, "deactivated_at": datetime.now(UTC)}
            await session.execute(update(User).where(User.id == people.finance.id).values(**away))
            await session.commit()
        assert await _payer(tenant, agent_id, people.nowhere.id) == owner
        assert agent_id in await _paid_by(tenant, tenant.owner)
        with pytest.raises(agent_carriers.CarrierError, match="name one"):
            await _charge(tenant, "agent", agent_id, None, quota=True)


async def test_the_notice_of_a_stopped_agent_leaves_out_whose_quota_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database
    from app.services import assignment_engine, quota_exhausted_notice
    from app.services.quota import QuotaExceededError

    told: list[uuid.UUID | None] = []

    async def _notice(*_args: Any, payer_told: uuid.UUID | None, **_kwargs: Any) -> bool:
        told.append(payer_told)
        return True

    async with _tenant() as tenant:
        people = await _people(tenant)
        monkeypatch.setattr(database, "async_session", tenant.sessions)
        monkeypatch.setattr(quota_exhausted_notice, "notify_quota_exhausted_once", _notice)
        async with tenant.sessions() as session:
            agent = await session.get(Agent, tenant.agents["plain"])
        refusal = QuotaExceededError("agentic", 10, 10, "monthly")
        for quota in (False, True):
            await _charge(tenant, "agent", tenant.agents["plain"], people.legal, quota=quota)
            await assignment_engine._notify_quota_exhausted(None, agent, refusal, where="delivery")
        platform = QuotaExceededError("agentic", 10, 10, "monthly", platform_wide=True)
        await assignment_engine._notify_quota_exhausted(None, agent, platform, where="delivery")
    assert told == [tenant.owner.id, people.legal.id, None]


async def test_a_carrier_wins_over_the_cost_department_of_a_built_in_agent() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        legal, run = tenant.agents["legal"], tenant.runs["legal"][0]
        now = datetime.now(UTC) - timedelta(minutes=5)
        before = _trace(now, agent_id=legal, assignment_run_id=run)
        assert _placed((await _flush(tenant, before))[before.id]) == (tenant.departments["Legal"], BASIS_AGENT)
        await _charge(tenant, "agent", legal, people.finance)
        after = _trace(datetime.now(UTC), agent_id=legal, assignment_run_id=run)
        # A sub-agent of that run, built-in and carried by nobody, serves the run it works for.
        child = _trace(
            datetime.now(UTC), source="agent-chat", agent_id=tenant.agents["finance"], parent_trace_id=after.id
        )
        assert _placed((await _flush(tenant, after))[after.id]) == (tenant.departments["Finance"], BASIS_CARRIER)
        assert _placed((await _flush(tenant, child))[child.id]) == (tenant.departments["Finance"], BASIS_CARRIER)


async def test_a_deactivated_carrier_falls_back_to_the_owner_and_is_reported() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        plain = tenant.agents["plain"]
        view = await _charge(tenant, "agent", plain, people.legal)
        assert view["carrier"]["active"] is True and view["carried_by_user_id"] == str(people.legal.id)
        async with tenant.sessions() as session:
            await session.execute(
                update(User).where(User.id == people.legal.id).values(is_active=False, deactivated_at=datetime.now(UTC))
            )
            await session.commit()
        assert await _payer(tenant, plain, people.finance.id) == str(tenant.owner.id)
        now = _trace(datetime.now(UTC), source="agent-chat", agent_id=plain, user_id=people.finance.id)
        assert _placed((await _flush(tenant, now))[now.id]) == (tenant.departments["Office"], BASIS_OWNER)
        async with tenant.sessions() as session:
            [listed] = await agent_carriers.describe_carriers(session)
        assert listed["carrier"]["email"] == people.legal.email
        assert listed["carrier"]["active"] is False and listed["carried_by_user_id"] is None
        with pytest.raises(agent_carriers.CarrierError, match="deactivated"):
            await _charge(tenant, "agent", plain, people.legal)


async def test_the_payer_of_an_agent_is_named_with_what_decides_it() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        plain, builtin = tenant.agents["plain"], tenant.agents["finance"]

        async def payer(agent_id: uuid.UUID) -> Any:
            async with tenant.sessions() as session:
                [view] = await agent_carriers.describe_carriers(session, kind="agent", entity_id=agent_id)
                return view["payer"] and (view["payer"]["via"], view["payer"]["email"])

        assert await payer(plain) == ("owner", tenant.owner.email)
        assert await payer(builtin) is None
        await _charge(tenant, "fleet", await _fleet_of(tenant, builtin), people.legal)
        assert await payer(builtin) == ("fleet", people.legal.email)
        await _charge(tenant, "agent", builtin, people.finance)
        assert await payer(builtin) == ("agent", people.finance.email)


async def _departments_by_age(tenant: Tenant, ids: list[uuid.UUID]) -> list[tuple[uuid.UUID | None, str | None]]:
    async with tenant.sessions() as session:
        rows = {row.id: row for row in (await session.execute(select(LLMTrace).where(LLMTrace.id.in_(ids)))).scalars()}
    return [_placed(rows[trace_id]) for trace_id in ids]


async def _finish(tenant: Tenant) -> None:
    from app.services.tracing.attribution_backfill import run_attribution_backfill

    async with tenant.sessions() as session:
        for _ in range(10):
            if (await run_attribution_backfill(session, budget_seconds=600)).completed:
                return
    raise AssertionError("the walk did not complete")


async def test_history_moves_from_the_chosen_day_only_and_the_total_stays() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        plain = tenant.agents["plain"]
        now = datetime.now(UTC) - timedelta(minutes=5)
        traces = [
            _trace(now - timedelta(days=age), source="agent-chat", agent_id=plain, user_id=people.legal.id)
            for age in (0, 10, 40)
        ]
        await _flush(tenant, *traces)
        ids = [trace.id for trace in traces]
        await _walk(tenant)
        office = (tenant.departments["Office"], BASIS_OWNER)
        finance = (tenant.departments["Finance"], BASIS_CARRIER)

        # Set from now: nothing stored moves, not even when the whole history is resolved again.
        await _charge(tenant, "agent", plain, people.finance)
        await _walk(tenant, rewrite=True)
        assert await _departments_by_age(tenant, ids) == [office, office, office]
        before = await _call(tenant.admin, metric="traces", group_by="department", period="90d")

        # Set from a past day, twice in a row while the first walk still runs: the days before stay as they are.
        since = date.today() - timedelta(days=20)
        await _charge(tenant, "agent", plain, people.finance, since=since)
        await _charge(tenant, "agent", tenant.agents["legal"], people.finance, since=since + timedelta(days=5))
        async with tenant.sessions() as session:
            bound = await session.execute(text("SELECT department_rewrite_from FROM trace_attribution_backfill"))
            assert bound.scalar_one() == since
        await _finish(tenant)
        assert await _departments_by_age(tenant, ids) == [finance, finance, office]
        after = await _call(tenant.admin, metric="traces", group_by="department", period="90d")
        assert _by_label(after) == {"Finance": 2, "Office": 1}
        assert after["totals"]["trace_count"] == before["totals"]["trace_count"] == 3

        # The live stamp and the walk agree on the same usage.
        live = _trace(datetime.now(UTC), source="agent-chat", agent_id=plain, user_id=people.legal.id)
        assert _placed((await _flush(tenant, live))[live.id]) == finance
        await _walk(tenant, rewrite=True)
        assert await _departments_by_age(tenant, [*ids, live.id]) == [finance, finance, office, finance]


async def test_the_rollup_of_a_purged_day_follows_the_carrier_in_force_that_day() -> None:
    async with _tenant() as tenant:
        people = await _people(tenant)
        legal = tenant.agents["legal"]
        since = date.today() - timedelta(days=20)
        carried_day, earlier_day = since, since - timedelta(days=1)
        async with tenant.sessions() as session:
            session.add_all(
                _rollup_row(tenant, day, trace_count=4, total_cost=1.5) for day in (carried_day, earlier_day)
            )
            await session.commit()
        await _charge(tenant, "agent", legal, people.finance, since=since)
        await _walk(tenant, rewrite=True)
        [carried] = await _rollup(tenant, carried_day)
        [earlier] = await _rollup(tenant, earlier_day)
        assert (carried.department_id, carried.department_basis) == (tenant.departments["Finance"], BASIS_CARRIER)
        assert (earlier.department_id, earlier.department_basis) == (tenant.departments["Legal"], BASIS_AGENT)
        assert carried.total_cost == earlier.total_cost == 1.5


async def test_usage_with_no_agent_never_has_a_carrier() -> None:
    async with _tenant() as tenant:
        people: People = await _people(tenant)
        assistant = _trace(datetime.now(UTC), source="general-chat", user_id=people.legal.id)
        assert _placed((await _flush(tenant, assistant))[assistant.id]) == (tenant.departments["Legal"], BASIS_PERSON)


async def test_the_tools_set_and_read_a_carrier_for_an_administrator_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database
    from app.services.builtin_tools.platform_admin import (
        GET_COST_CARRIERS,
        SET_COST_CARRIER,
        build_platform_admin_tools,
    )

    async with _tenant() as tenant:
        people = await _people(tenant)
        monkeypatch.setattr(database, "async_session", tenant.sessions)
        fleet_id = str(await _fleet_of(tenant, tenant.agents["finance"]))
        wanted = {"kind": "fleet", "id": fleet_id, "person": people.legal.email.upper()}

        _defs, refused = build_platform_admin_tools(str(tenant.owner.id))
        assert str(await refused[SET_COST_CARRIER](**wanted)).startswith("Error 403")
        assert str(await refused[GET_COST_CARRIERS]()).startswith("Error 403")

        _defs, admin = build_platform_admin_tools(str(tenant.admin.id))
        assert json.loads(str(await admin[GET_COST_CARRIERS]())) == {"carriers": []}
        view = json.loads(str(await admin[SET_COST_CARRIER](**wanted)))
        assert view["name"] == "Finance Office" and view["carrier"]["email"] == people.legal.email
        assert json.loads(str(await admin[GET_COST_CARRIERS]())) == {"carriers": [view]}
        tomorrow = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
        for wrong, said in (
            ({"since": tomorrow}, "past day"),
            ({"since": "26 Dec"}, "ISO day"),
            ({"person": "nobody@example.test"}, "No person"),
            ({"id": str(uuid.uuid4())}, "No fleet"),
            ({"kind": "group"}, "kind is one of"),
        ):
            assert said in str(await admin[SET_COST_CARRIER](**{**wanted, **wrong}))
        assert view["carrier"]["quota"] is False
        moved = json.loads(str(await admin[SET_COST_CARRIER](**{**wanted, "quota": True})))
        assert moved["carrier"]["quota"] is True
        cleared = json.loads(str(await admin[SET_COST_CARRIER](**{**wanted, "person": "owner"})))
        assert cleared["carrier"] is None
        async with tenant.sessions() as session:
            audit = await session.execute(
                text("SELECT summary FROM audit_logs WHERE entity_type = 'fleet' ORDER BY created_at")
            )
            summaries = list(audit.scalars())
        assert len(summaries) == 3
        assert f"to {people.legal.email}" in summaries[0] and "quota" not in summaries[0]
        assert "with the quota of the runs nobody starts" in summaries[1] and "to nobody" in summaries[2]
