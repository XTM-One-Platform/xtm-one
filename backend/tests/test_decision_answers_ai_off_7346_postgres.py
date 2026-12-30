# SPDX-License-Identifier: Apache-2.0

"""#7346 on PostgreSQL: with AI off, "Waiting for me" offers only the answers the platform accepts.

A decision on a case is answered and the case moves; its agent goes on with the answer once AI is back. A
question that resumes an agent is read only with its reason, refused on every route, and can be dismissed.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select, true

from app.api.v1 import decisions as decisions_api
from app.api.v1 import work_items as work_items_api
from app.core.config import settings
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.ctem_case import CtemCase
from app.models.decision import Decision, DecisionEvent
from app.models.flow import Flow
from app.models.flow_run import FlowRun
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import (
    agentic_gate,
    decision_ai_gate,
    decision_inbox,
    decision_router,
    fleet_health_signals,
    work_item,
    work_item_context,
)
from app.services import decision_answer_links as answer_links
from app.services import work_item_answer_consumers as consumers
from app.services.decision_cards import _refusal_key, held_answer_key
from tests import test_ctem_accept_covers_7282_postgres as cases

pytestmark = pytest.mark.integration

world = cases.world
_platform = cases._platform

OFF, UNLICENSED = agentic_gate.AI_DISABLED_CODE, agentic_gate.LICENSE_REQUIRED_CODE
ASK = {"question": "Ship it?", "options": [{"key": "A", "label": "Ship"}, {"key": "B", "label": "Hold"}]}


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The platform's AI state, switched by the test, and the owner runs the platform starts."""
    state: dict[str, Any] = {"refusal": OFF, "started": []}

    async def refusal(_db: Any) -> str | None:
        found: str | None = state["refusal"]
        return found

    async def start(_db: Any, **kwargs: Any) -> object:
        state["started"].append(kwargs)
        return object()

    monkeypatch.setattr(decision_ai_gate, "platform_refusal", refusal)
    monkeypatch.setattr("app.services.sub_agent.create_sub_agent_task", start)
    monkeypatch.setattr(settings, "decisions_read_enabled", True)
    monkeypatch.setattr(settings, "secret_key", "s7346-secret-key-0123456789abcdef")
    decision_inbox._switch_cache.clear()
    return state


async def _seed(world: Any) -> dict[str, str]:
    """A paused question, two parked flows (one whose graph needs a model), an agent's item and a person's own."""
    ids = {name: uuid.uuid4() for name in ("run", "plain", "smart", "item", "own")}
    async with world.sessions() as session:
        flows = {
            "plain": Flow(id=uuid.uuid4(), user_id=world.person, name="Plain", graph={"nodes": [], "edges": []}),
            "smart": Flow(
                id=uuid.uuid4(),
                user_id=world.person,
                name="Smart",
                graph={"nodes": [{"id": "n", "kind": "no.such.kind"}], "edges": []},
            ),
        }
        session.add_all(flows.values())
        await session.flush()
        run = AssignmentRun(id=ids["run"], agent_id=world.agent, user_id=world.person, status="running")
        parked = [
            FlowRun(
                id=ids[name],
                flow_id=flow.id,
                user_id=world.person,
                graph=flow.graph,
                status="running",
                state={},
                trigger_type="manual",
            )
            for name, flow in flows.items()
        ]
        items = [
            WorkItem(id=ids["item"], user_id=world.person, owner_agent_id=world.agent, title="Agent's", status="open"),
            WorkItem(id=ids["own"], user_id=world.person, title="Mine", status="open"),
        ]
        session.add_all([run, *parked, *items])
        await session.commit()
        run.status, run.human_input_question = "awaiting_human", "Which feed?"
        for flow_run in parked:
            flow_run.status = "awaiting"
            flow_run.state = {"waiting": {"kind": "human", "question": "Send it?", "step_id": "s1", "node": "ask"}}
        for item in items:
            item.needs_human, item.status, item.ask = True, "blocked", ASK
        await session.commit()
    kinds = {"run": "run", "plain": "flow_run", "smart": "flow_run", "item": "work_item", "own": "work_item"}
    return {name: f"{kinds[name]}:{value}" for name, value in ids.items()}


async def _listed(world: Any) -> dict[str, dict[str, Any]]:
    async with world.sessions() as session:
        person = await session.get(User, world.person)
        return {row["id"]: row for row in (await decision_inbox.waiting_for(session, person))["items"]}


async def _refused(world: Any, decision: str) -> HTTPException:
    async with world.sessions() as session:
        person = await session.get(User, world.person)
        with pytest.raises(HTTPException) as refused:
            await decisions_api.answer(decision, decisions_api.DecisionAnswer(option="A"), user=person, db=session)
        return refused.value


async def test_a_case_decision_is_answered_and_its_agent_goes_on_once_ai_is_back(
    world: Any, ai: dict[str, Any]
) -> None:
    case_id = await cases._case(world, "srv-a")
    item = await cases._file(world, case_id, cases.REMEDIATION_ASK, "remediation")
    row = (await _listed(world))[f"work_item:{item['id']}"]
    assert row["answer_blocked"] is None and row["can_answer"] is True

    async with world.sessions() as session:
        person = await session.get(User, world.person)
        body = decisions_api.DecisionAnswer(option="B")
        said = await decisions_api.answer(f"work_item:{item['id']}", body, user=person, db=session)
    assert said["status"] == "open" and said["answer_warning"] == consumers.AI_OFF
    async with world.sessions() as session:
        agent = await session.get(Agent, world.agent)
        assert agent is not None and said["answer_warning_agent"] == agent.name, "the screens name the agent"
    assert held_answer_key(said) == "card_answer_held_ai_off"
    async with world.sessions() as session:
        assert (await session.get(CtemCase, case_id)).state != "waiting_decision", "the case moved"
        kept = (await session.get(WorkItem, uuid.UUID(item["id"]))).payload["answer"]
    assert (kept["option"], kept["unapplied"], kept["unapplied_reason"]) == ("B", True, consumers.AI_OFF)

    # The page says what is true: it waits for AI, not for someone to ask the agent, and is never missing an automation.
    stored = await work_item.get_work_item(item["id"], user_id=str(world.person))
    assert stored is not None
    [described] = await work_item_context.describe_work_items([stored], viewer=person)
    assert described["context"]["pickup"]["state"] == "waiting_for_ai"
    assert described["context"]["pickup"]["auto_cancel_at"] is None
    async with world.sessions() as session:
        later = datetime.now(UTC) + timedelta(hours=1)
        assert await fleet_health_signals._answered_unapplied(session, true(), later) == ([], [])

    # Nothing starts while AI is off, whatever asks for the answer to be applied.
    assert await consumers.apply_answers_held_while_ai_off() == 0
    assert (await consumers.apply_unapplied_answers(agent_id=world.agent))["started"] == []
    assert ai["started"] == []

    ai["refusal"] = None
    assert await consumers.apply_answers_held_while_ai_off() == 1
    [run] = ai["started"]
    assert run["user_id"] == str(world.person) and run["run_payload"] == {"work_item_id": item["id"]}
    assert await consumers.apply_answers_held_while_ai_off() == 0, "applied once"


@pytest.mark.parametrize("code", [OFF, UNLICENSED])
async def test_an_answer_that_resumes_an_agent_is_read_only_until_ai_is_back(
    world: Any, ai: dict[str, Any], code: str
) -> None:
    ids = await _seed(world)
    ai["refusal"] = code
    listed = await _listed(world)
    blocked = {name for name, key in ids.items() if listed[key]["answer_blocked"]}
    # A flow with no AI step resumes without a model, but a flow needs the licence.
    assert blocked == {"run", "smart", "item"} | ({"plain"} if code == UNLICENSED else set())
    for name in blocked:
        row = listed[ids[name]]
        assert row["answer_blocked"] == {"code": code, "scope": "platform"} and row["can_dismiss"] is True
        refused = await _refused(world, ids[name])
        assert refused.status_code == 403 and agentic_gate.refusal_code(refused) == code
        assert _refusal_key(refused) == f"card_decision_{code}"
    async with world.sessions() as session:
        person = await session.get(User, world.person)
        own = ids["item"].partition(":")[2]
        with pytest.raises(HTTPException) as refused_item:
            await work_items_api.answer_work_item(own, work_items_api.WorkItemAnswer(option="A"), user=person)
        assert agentic_gate.refusal_code(refused_item.value) == code
        events = (await session.execute(select(DecisionEvent).where(DecisionEvent.event == "refused"))).scalars().all()
        assert len(events) == len(blocked), "each refusal is on the decision's audit"
        said = await decision_router.answer_decision(session, ids["own"], person, option="A")
        assert "answer_warning" not in said, "a person's own item records the choice, nothing waits"

    ai["refusal"] = None
    listed = await _listed(world)
    assert all(not listed[ids[name]]["answer_blocked"] for name in blocked)
    async with world.sessions() as session:
        person = await session.get(User, world.person)
        again = await decision_router.answer_decision(session, ids["item"], person, option="A")
        assert again["status"] == "open" and "answer_warning" not in again


async def test_a_blocked_decision_is_dismissed_on_any_edition(world: Any, ai: dict[str, Any]) -> None:
    ids = await _seed(world)
    ai["refusal"] = UNLICENSED
    for name, ended in (("run", "completed"), ("smart", "cancelled"), ("item", "cancelled")):
        async with world.sessions() as session:
            person = await session.get(User, world.person)
            out = await decisions_api.dismiss(ids[name], user=person, db=session)
            await session.commit()
        assert out == {"id": ids[name], "status": ended}
    assert not {ids["run"], ids["smart"], ids["item"]} & set(await _listed(world))
    async with world.sessions() as session:
        person = await session.get(User, world.person)
        with pytest.raises(HTTPException) as gone:
            await decisions_api.dismiss(ids["run"], user=person, db=session)
        assert gone.value.status_code == 409
        stranger = User(id=uuid.uuid4(), email="other@example.com", full_name="Other")
        session.add(stranger)
        await session.commit()
        with pytest.raises(HTTPException) as refused:
            await decisions_api.dismiss(ids["own"], user=stranger, db=session)
        assert refused.value.status_code in (403, 404)
    assert ai["started"] == []


async def test_an_answer_link_follows_the_same_rule(world: Any, ai: dict[str, Any]) -> None:
    ids = await _seed(world)
    async with world.sessions() as session:
        person = await session.get(User, world.person)
        row = (
            await session.execute(
                select(Decision).where(Decision.source_id == uuid.UUID(ids["item"].partition(":")[2]))
            )
        ).scalar_one()
        token = answer_links.mint_token(row.id, "A", person.id, "email", int(time.time()) + 3600)
        view = await decisions_api.read_answer_link(token, user=person, db=session)
        assert view["answer_blocked"] == {"code": OFF, "scope": "platform"} and view["status"] == "open"
        with pytest.raises(HTTPException) as refused:
            await decisions_api.answer_by_link(token, decisions_api.LinkAnswer(), user=person, db=session)
        assert agentic_gate.refusal_code(refused.value) == OFF
    ai["refusal"] = None
    async with world.sessions() as session:
        person = await session.get(User, world.person)
        assert (await decisions_api.read_answer_link(token, user=person, db=session))["answer_blocked"] is None
        answered = await decisions_api.answer_by_link(token, decisions_api.LinkAnswer(), user=person, db=session)
        assert answered["answered_now"] is True


async def test_a_person_whose_group_has_no_ai_starts_no_agent(
    world: Any, ai: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The platform's AI is on, so the case's agent would start at once: their answer is refused."""
    ids = await _seed(world)
    item = await cases._file(world, await cases._case(world, "srv-a"), cases.REMEDIATION_ASK, "remediation")
    ai["refusal"] = None

    async def group_off(_db: Any, _user_id: Any) -> agentic_gate.AgenticVerdict:
        return agentic_gate.AgenticVerdict(OFF, by_group=True)

    monkeypatch.setattr(agentic_gate, "group_verdict", group_off)
    listed = await _listed(world)
    blocked = {key for key, row in listed.items() if row["answer_blocked"]}
    assert blocked == {ids["run"], ids["smart"], ids["item"], f"work_item:{item['id']}"}
    assert listed[ids["run"]]["answer_blocked"] == {"code": OFF, "scope": "group"}
    refused = await _refused(world, f"work_item:{item['id']}")
    assert agentic_gate.refusal_is_personal(refused)
    assert _refusal_key(refused) == "card_decision_ai_disabled_group"


async def test_an_answer_that_waits_for_ai_is_never_cancelled_for_inactivity(world: Any) -> None:
    """Its case may be closed meanwhile: the answer still waits for its agent."""
    old = datetime.now(UTC) - timedelta(days=30)
    held = {"answer": {"option": "A", "unapplied": True, "unapplied_reason": consumers.AI_OFF}}
    applied = {"answer": {"option": "A", "unapplied": False}}
    ids = {}
    async with world.sessions() as session:
        for name, payload in {"held": held, "applied": applied, "none": None}.items():
            row = WorkItem(
                id=uuid.uuid4(),
                user_id=world.person,
                owner_agent_id=world.agent,
                title=name,
                status="open",
                payload=payload,
            )
            row.created_at = row.last_activity_at = old
            session.add(row)
            ids[name] = row.id
        await session.commit()
    assert (await work_item.reap_work_items(abandon_days=14, retain_days=0))["cancelled"] == 2
    async with world.sessions() as session:
        kept = {name for name, wid in ids.items() if (await session.get(WorkItem, wid)).status == "open"}
    assert kept == {"held"}


def test_a_grouped_case_answer_is_kept_with_who_gave_it() -> None:
    member = WorkItem(payload={"keep": 1, "answer": {"option": "approve", "via_group": "g"}})
    consumers.hold_for_ai(member, person="p")
    assert member.payload == {
        "keep": 1,
        "answer": {
            "option": "approve",
            "via_group": "g",
            "unapplied": True,
            "unapplied_reason": consumers.AI_OFF,
            "by_user_id": "p",
        },
    }
    assert consumers.unavailable_owner_text(consumers.AI_OFF, "Analyst").startswith("AI is off on this platform")
