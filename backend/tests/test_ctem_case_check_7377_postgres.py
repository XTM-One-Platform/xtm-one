# SPDX-License-Identifier: Apache-2.0

"""#7377 on PostgreSQL: a person asks for a check of an open case, and the page follows it to its result."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import select

from app.api.v1 import ctem_cases as api
from app.models.assignment import Assignment
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.fleet import Fleet, FleetMember
from app.models.platform_timer import PlatformTimer
from app.models.user import User
from app.services import run_limits
from app.services.ctem.cases import case_check, case_check_limit, case_publish, case_routing, close_cancel
from app.services.ctem.cases import cases as rules
from app.services.ctem.core import access
from app.services.ctem.scoping import case_history, loop_requests
from app.services.workspaces import create_workspace
from tests import test_ctem_settled_devices_6685_postgres as base
from tests.test_ctem_accept_covers_7282_postgres import _case
from tests.test_work_item_workspace_scope_postgres import _make_agent, _make_user, _pointed_at_db

pytestmark = pytest.mark.integration

world = base.world


@pytest.fixture(autouse=True)
async def _platform(world: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """A fleet that runs every case, its check automation on, and an administrator."""
    async with world.sessions() as session:
        person = await _make_user(session, email="person@example.com", is_admin=True)
        reader = await _make_user(session, email="reader@example.com")
        agent = await _make_agent(session)
        agent.user_id = person.id
        space = await create_workspace(session, user_id=person.id, name="Loop")
        fleet = Fleet(
            user_id=person.id, slug="loop", name="Loop", workspace_id=space.id, orchestrator_agent_id=agent.id
        )
        session.add(fleet)
        await session.flush()
        session.add(FleetMember(fleet_id=fleet.id, agent_id=agent.id, role="member"))
        listener = Assignment(
            id=uuid.uuid4(),
            agent_id=agent.id,
            user_id=person.id,
            name="Case check requested",
            trigger_type="platform_event",
            trigger_config={"event": [loop_requests.CASE_CHECK_REQUESTED]},
            prompt="Check.",
            enabled=True,
        )
        session.add(listener)
        await session.commit()
        world.person, world.reader, world.agent, world.listener = person.id, reader.id, agent.id, listener.id
        world.fleets = [
            case_routing.CaseFleet(
                token="loop",
                key="loop",
                fleet_id=str(fleet.id),
                slug="loop",
                name="Loop",
                paths=None,
                active=True,
                is_builtin=True,
                created_at=datetime.now(UTC),
            )
        ]
    world.published = []

    async def fleets(_db: Any) -> list[case_routing.CaseFleet]:
        return list(world.fleets)

    async def publish(events: Any) -> None:
        world.published += [name for name, _data, _id in events.items]

    monkeypatch.setattr(case_routing, "case_fleets", fleets)
    monkeypatch.setattr(case_publish, "publish_pending", publish)
    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    async with _pointed_at_db(world.sessions):
        yield


def _matched(*names: str) -> dict[str, Any]:
    """A gate decision that matched the inventory assets *names*."""
    return {"outcome": "case", "state": "confirmed", "scope": {}, "reconcile": {"assets": list(names)}}


async def _ask(world: Any, case_id: uuid.UUID, who: uuid.UUID | None = None) -> dict[str, Any]:
    async with world.sessions() as session:
        user = await session.get(User, who or world.person)
        view: dict[str, Any] = await api.check_ctem_case_now(case_id, session, user, None)
        return view


async def _page(world: Any, case_id: uuid.UUID) -> dict[str, Any]:
    async with world.sessions() as session:
        body = await api.get_ctem_case(case_id, Response(), session, await session.get(User, world.person))
        return dict(body["check"])


async def _events(world: Any, case_id: uuid.UUID) -> list[CtemCaseEvent]:
    async with world.sessions() as session:
        return list((await case_history.events_of(session, [case_id])).get(case_id, []))


async def _record(world: Any, case_id: uuid.UUID, *, by_check: bool = True, **value: Any) -> None:
    limit = {"kind": case_check.LIMIT_KIND, "subject": str(case_id)} if by_check else None
    async with world.sessions() as session:
        case = await session.get(CtemCase, case_id)
        history = (await case_history.events_of(session, [case_id])).get(case_id, [])
        result = {"source": "Scanner", "read_at": datetime.now(UTC).isoformat(), "summary": "Read again.", **value}
        with run_limits.reopened_limit({run_limits.RUN_LIMIT_PAYLOAD_KEY: limit}):
            await case_check.record_result(
                session, case, result, actor=str(world.agent), history=history, now=datetime.now(UTC)
            )
        await session.commit()


def _run(case_id: uuid.UUID) -> Any:
    return SimpleNamespace(trigger_context={"event": loop_requests.CASE_CHECK_REQUESTED, "object_id": str(case_id)})


async def test_one_click_asks_once_in_the_name_of_the_person(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    assert await _page(world, case_id) == {"last": None, "unavailable": None}
    view = await _ask(world, case_id)
    assert view["last"]["state"] == "running" and view["unavailable"]["reason"] == "running"
    (row,) = [e for e in await _events(world, case_id) if e.kind == loop_requests.LOOP_REQUESTED]
    assert (row.actor, row.to_value) == (str(world.person), loop_requests.CHECK)
    assert world.published == [loop_requests.CASE_CHECK_REQUESTED]
    with pytest.raises(HTTPException) as again:
        await _ask(world, case_id)
    assert again.value.status_code == 409 and "already running" in again.value.detail
    assert world.published == [loop_requests.CASE_CHECK_REQUESTED]


async def test_the_route_refuses_a_reader_a_closed_case_and_a_case_nobody_runs(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = await _case(world, "srv-a")

    async def view_only(_db: Any, _user_id: object) -> str:
        return "view"

    monkeypatch.setattr(access, "group_right", view_only)
    with pytest.raises(HTTPException) as denied:
        await _ask(world, case_id, world.reader)
    assert denied.value.status_code == 403
    async with world.sessions() as session:
        (await session.get(Assignment, world.listener)).enabled = False
        await session.commit()
    assert (await _page(world, case_id))["unavailable"]["reason"] == case_check.NO_AUTOMATION
    world.fleets.clear()
    assert (await _page(world, case_id))["unavailable"]["reason"] == case_check.NO_FLEET
    with pytest.raises(HTTPException) as unowned:
        await _ask(world, case_id)
    assert unowned.value.status_code == 409 and "No active fleet" in unowned.value.detail
    async with world.sessions() as session:
        (await session.get(CtemCase, case_id)).state = "resolved"
        await session.commit()
    assert (await _page(world, case_id))["unavailable"] is None
    with pytest.raises(HTTPException) as closed:
        await _ask(world, case_id)
    assert closed.value.status_code == 409 and "closed" in closed.value.detail
    assert world.published == []


async def test_the_result_covers_the_open_devices_and_only_then_lets_the_case_close(world: Any) -> None:
    case_id = await _case(world, "srv-a", decision=_matched("srv-a", "lap-c"))
    with pytest.raises(rules.CaseRuleError, match="only by a check"):
        await _record(world, case_id, by_check=False, status="read", devices=[])
    await _ask(world, case_id)
    with pytest.raises(rules.CaseRuleError, match="before the check was asked"):
        old = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        await _record(world, case_id, status="read", read_at=old, devices=[{"name": "srv-a", "open": False}])
    with pytest.raises(rules.CaseRuleError, match="devices is empty"):
        await _record(world, case_id, status="read", devices=[])
    assert await case_check_limit._unproven_close(str(case_id))
    await _record(world, case_id, status="read", devices=[{"name": "srv-a", "open": False}])
    last = (await _page(world, case_id))["last"]
    assert (last["state"], last["devices_read"], last["devices_open"], last["devices_not_read"]) == ("read", 1, 0, 1)
    assert await case_check_limit._unproven_close(str(case_id))
    both = [{"name": "SRV-A", "open": False}, {"name": "lap-c", "open": False}]
    await _record(world, case_id, status="read", devices=both)
    assert await case_check_limit._unproven_close(str(case_id)) is None


async def test_a_case_with_a_member_that_names_no_device_is_never_proven_by_a_read(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    await _ask(world, case_id)
    await _record(world, case_id, status="read", devices=[{"name": "some-other-host", "open": False}])
    assert await case_check_limit._unproven_close(str(case_id))


async def test_a_failed_read_carries_no_device_and_a_run_cut_short_reads_as_failed(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    await _ask(world, case_id)
    with pytest.raises(rules.CaseRuleError, match="lists no device"):
        await _record(world, case_id, status="failed", devices=[{"name": "srv-a", "open": False}])
    await _record(world, case_id, status="failed", summary="The scanner refused the connection.")
    last = (await _page(world, case_id))["last"]
    assert (last["state"], last["devices_open"]) == ("failed", None)
    # The end of a run that recorded its result writes nothing more.
    await case_check.finish(_run(case_id))
    assert len([e for e in await _events(world, case_id) if e.kind == case_check.CASE_CHECK]) == 1

    other = await _case(world, "lap-c", keys=["patch:vulnerability/other"])
    await _ask(world, other)
    await case_check.start(_run(other))
    await case_check.finish(_run(other))
    last = (await _page(world, other))["last"]
    assert (last["state"], last["source"], last["summary"]) == ("failed", None, None)


async def test_the_planned_next_check_is_the_same_after_a_check_that_failed(world: Any) -> None:
    case_id = await _case(world, "srv-a")
    due = datetime.now(UTC).replace(microsecond=0) + timedelta(days=10)
    async with world.sessions() as session:
        session.add(
            PlatformTimer(
                user_id=world.person, agent_id=world.agent, correlation_key=f"ctem-loop-reminder:{case_id}", due_at=due
            )
        )
        await session.commit()
    await _ask(world, case_id)
    await case_check.start(_run(case_id))
    await case_check.finish(_run(case_id))
    async with world.sessions() as session:
        (timer,) = (await session.execute(select(PlatformTimer))).scalars().all()
        assert (timer.state, timer.due_at) == ("armed", due)
        # Closing the case is what cancels it.
        case = await session.get(CtemCase, case_id)
        await close_cancel.cancel_on_close(
            session, case, state="resolved", actor=str(world.person), actor_kind="user", now=datetime.now(UTC)
        )
        await session.commit()
        await session.refresh(timer)
        assert timer.state != "armed"
