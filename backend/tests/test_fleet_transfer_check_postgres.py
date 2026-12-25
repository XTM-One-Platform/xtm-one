"""The transfer check of a fleet, on PostgreSQL (#6651).

* **Complete:** every integration the new owner cannot see is named with the
  agents that bind it, however many; one shared with them is not.
* **Cut:** the handovers deactivated, the automations that stop hearing, what
  stays filed under the former owner, the workspace.
* **Harmless:** the check changes nothing and is refused when the transfer is.
* **Same answer:** the transfer reports what the check announced.
* **Quota:** for an administrator only.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import func, select

from app.api.v1.fleets import transfer_fleet_endpoint
from app.api.v1.schemas.fleet import FleetTransfer
from app.models.assignment import Assignment
from app.models.audit_log import AuditLog
from app.models.integration import Integration
from app.models.shared_state import SharedState
from app.models.work_item import WorkItem
from app.services import fleet_transfer_check as check_service
from app.services.builtin_tools.fleets import build_fleet_tools
from app.services.fleet_transfer import transfer_fleet
from app.services.fleet_transfer_check import QuotaOutlook, check_fleet_transfer
from tests.test_fleet_transfer_postgres import _agent, _database, _fleet, _user

pytestmark = pytest.mark.integration


async def _integration(session: Any, owner: Any, name: str, provider: str, **fields: Any) -> Integration:
    row = Integration(id=uuid.uuid4(), user_id=owner.id, name=name, provider=provider, **fields)
    session.add(row)
    await session.flush()
    return row


async def _world(session: Any) -> dict[str, Any]:
    alice = await _user(session, "alice")
    bob = await _user(session, "bob")
    private = [await _integration(session, alice, f"Private {n:02d}", f"provider{n}") for n in range(12)]
    shared = await _integration(session, alice, "Shared", "jira", shared_user_ids=[str(bob.id)])
    bindings = {row.provider: str(row.id) for row in private}
    outside = await _agent(session, alice, "Outside")
    dev = await _agent(session, alice, "Dev", integration_bindings={"provider0": str(private[0].id)})
    lead = await _agent(
        session,
        alice,
        "Lead",
        integration_bindings={**bindings, "jira": str(shared.id)},
        handover_agent_ids=[str(dev.id), str(outside.id)],
    )
    for name, trigger, config in (
        ("Every event", "platform_event", {"event": "run.failed", "scope": "all"}),
        ("Own events", "platform_event", {"event": "run.failed", "scope": "own"}),
        ("New mail", "integration_event", {"provider": "provider3", "event": "new"}),
        ("New ticket", "integration_event", {"provider": "jira", "event": "new"}),
    ):
        session.add(
            Assignment(
                agent_id=lead.id,
                user_id=alice.id,
                name=name,
                trigger_type=trigger,
                trigger_config=config,
                prompt="go",
                enabled=True,
            )
        )
    await session.commit()
    fleet = await _fleet(session, alice, [lead, dev])
    for status in ("open", "done"):
        session.add(WorkItem(title=status, user_id=alice.id, owner_agent_id=lead.id, status=status))
    session.add(SharedState(key="desk", value={}, user_id=alice.id, owner_agent_id=lead.id))
    await session.commit()
    return {"alice": alice, "bob": bob, "lead": lead, "dev": dev, "fleet": fleet, "private": private}


async def test_the_check_names_all_that_stops_and_changes_nothing() -> None:
    async with _database() as session:
        world = await _world(session)
        alice, bob, fleet, lead = world["alice"], world["bob"], world["fleet"], world["lead"]
        audits = (await session.execute(select(func.count()).select_from(AuditLog))).scalar_one()
        asked = {"actor": alice, "fleet": fleet, "new_owner_id": str(bob.id), "include_agents": True}

        result = await check_fleet_transfer(session, keep_access=False, **asked)
        impact = result.impact
        assert result.transferred is False and impact is not None
        assert [i.name for i in impact.integrations] == [f"Private {n:02d}" for n in range(12)]
        assert impact.integrations[0].agents == ["Dev", "Lead"]
        assert impact.integrations[1].agents == ["Lead"]
        assert [(h.from_agent, h.to_agent) for h in impact.handovers] == [("Lead", "Outside")]
        assert [(a.automation, a.reason) for a in impact.automations] == [
            ("Every event", "administrator_scope"),
            ("New mail", "integration"),
        ]
        assert (impact.open_work_items, impact.shared_states) == (1, 1)
        assert impact.workspace
        assert impact.quota is None

        await session.commit()
        await session.refresh(fleet)
        await session.refresh(lead)
        assert fleet.user_id == alice.id and lead.user_id == alice.id
        assert not lead.deprecated_handover_agent_ids
        assert (await session.execute(select(func.count()).select_from(AuditLog))).scalar_one() == audits

        done = await transfer_fleet(session, keep_access=False, **asked)
        assert done.transferred is True
        assert done.impact == impact


async def test_keeping_access_keeps_the_open_items_readable_by_the_agents() -> None:
    async with _database() as session:
        world = await _world(session)
        result = await check_fleet_transfer(
            session,
            actor=world["alice"],
            fleet=world["fleet"],
            new_owner_id=str(world["bob"].id),
            keep_access=True,
            include_agents=True,
        )
        assert result.impact is not None
        assert (result.impact.open_work_items, result.impact.shared_states) == (0, 1)


async def test_agents_that_stay_lose_nothing() -> None:
    async with _database() as session:
        world = await _world(session)
        result = await check_fleet_transfer(
            session,
            actor=world["alice"],
            fleet=world["fleet"],
            new_owner_id=str(world["bob"].id),
            keep_access=False,
            include_agents=False,
        )
        impact = result.impact
        assert impact is not None
        assert not (impact.integrations or impact.handovers or impact.automations or impact.open_work_items)


async def test_the_check_is_refused_when_the_transfer_is() -> None:
    async with _database() as session:
        world = await _world(session)
        with pytest.raises(HTTPException) as refused:
            await check_fleet_transfer(
                session,
                actor=world["bob"],
                fleet=world["fleet"],
                new_owner_id=str(world["bob"].id),
                keep_access=False,
                include_agents=True,
            )
        assert refused.value.status_code == 403


async def test_an_administrator_reads_the_quota_and_the_check_through_the_fleet_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def outlook(_db: Any, _owner: Any) -> QuotaOutlook:
        return QuotaOutlook(limit=3000, used=12, period="2026", shared_pool=False)

    monkeypatch.setattr(check_service, "_quota_outlook", outlook)
    async with _database() as session:
        world = await _world(session)
        admin = await _user(session, "admin")
        admin.role = "admin"
        await session.commit()
        fleet, bob = world["fleet"], world["bob"]

        answer = await _tool_check(admin, fleet, bob)
        assert "Nothing was transferred" in answer
        assert all(row.name in answer for row in world["private"])
        assert "12 used of 3000" in answer

        assert "quota" not in await _tool_check(world["alice"], fleet, bob)
        await session.refresh(fleet)
        assert fleet.user_id == world["alice"].id


async def _tool_check(user: Any, fleet: Any, new_owner: Any) -> str:
    _defs, executor = build_fleet_tools(str(user.id))
    handler = executor.handler("get_fleet")
    assert handler is not None
    return str(await handler(fleet_id=str(fleet.id), transfer_check_user_id=str(new_owner.id)))


async def test_the_route_checks_then_transfers_with_the_same_impact() -> None:
    async with _database() as session:
        world = await _world(session)
        alice, fleet = world["alice"], world["fleet"]
        fleet_id, bob_id = str(fleet.id), str(world["bob"].id)
        request = Request({"type": "http", "headers": [], "client": None})

        asked = FleetTransfer(user_id=bob_id, check_only=True)
        checked = await transfer_fleet_endpoint(fleet_id, asked, request, user=alice, db=session)
        assert checked.transferred is False and checked.impact is not None
        assert len(checked.impact.integrations) == 12
        assert checked.fleet.user_id == str(alice.id)
        await session.commit()
        await session.refresh(fleet)
        assert fleet.user_id == alice.id

        asked = FleetTransfer(user_id=bob_id, keep_access=False)
        done = await transfer_fleet_endpoint(fleet_id, asked, request, user=alice, db=session)
        assert done.transferred is True
        assert done.impact == checked.impact


async def test_an_item_handed_over_inside_the_fleet_is_not_counted_as_left_behind() -> None:
    async with _database() as session:
        world = await _world(session)
        alice, lead, dev = world["alice"], world["lead"], world["dev"]
        # Lead holds a handover to Dev and both move: Dev still reads what Lead handed it.
        session.add(
            WorkItem(
                title="handed", user_id=alice.id, owner_agent_id=dev.id, created_by_agent_id=lead.id, status="open"
            )
        )
        session.add(WorkItem(title="by hand", user_id=alice.id, owner_agent_id=dev.id, status="open"))
        await session.commit()
        result = await check_fleet_transfer(
            session,
            actor=alice,
            fleet=world["fleet"],
            new_owner_id=str(world["bob"].id),
            keep_access=False,
            include_agents=True,
        )
        assert result.impact is not None
        assert result.impact.open_work_items == 2
