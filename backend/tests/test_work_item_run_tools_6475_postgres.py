"""The run started to apply a person's answer can claim, read and complete that item (#6475).

The owner of a decision may carry no work-item tool: the run the platform
starts for its answer, or for a Re-check, is given the tools of that one item.
These tests read the tools the started run really gets, as the identity it
really acts with, against PostgreSQL.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every table on Base.metadata
import app.services.work_item as wi_service
from app.llm.base import ChatResponse
from app.models.ctem_case import CtemCaseEvent
from app.models.work_item import WorkItem
from app.models.workspace import Workspace
from app.services import work_item_answer_consumers as consumers
from app.services import work_item_run
from app.services.company_managed_writes import agent_writer, person_writer
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_decision_finish_1719_postgres import _asked
from tests.test_work_item_waiting_for_person_postgres import _row
from tests.test_work_item_workspace_scope_postgres import _make_user

pytestmark = pytest.mark.integration

_NOTICE = {"outcome": "rolled back", "owner_notice": {"to": "SOC lead", "text": "Rule 784 is gone", "sent": False}}


def _database() -> Any:
    return scratch_database("runitem", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True)


def _desk(user: Any, **overrides: Any) -> Any:
    from tests.test_prompt_guard_session_postgres import _agent

    agent = _agent(user)
    agent.id = uuid.uuid4()
    # A seeded role agent: company-managed, no built-in group with work items.
    agent.is_company_managed = True
    for name, value in overrides.items():
        setattr(agent, name, value)
    return agent


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The runs the platform started: what it asked ``create_sub_agent_task`` for."""
    runs: list[dict[str, Any]] = []

    async def _create(_db: object, **kwargs: Any) -> SimpleNamespace:
        runs.append(kwargs)
        return SimpleNamespace(id=uuid.uuid4(), metadata_json={})

    monkeypatch.setattr("app.services.sub_agent.create_sub_agent_task", _create)
    return runs


async def _run(monkeypatch: pytest.MonkeyPatch, session: Any, agent: Any, run: dict[str, Any], script: Any) -> None:
    """Run *agent* as the started task does, *script* standing for the model: it gets the tools and calls them."""
    from app.services import nova_engine
    from app.services.agent_chat import run_agent_chat
    from tests.test_prompt_guard_session_postgres import _stub_turn

    ran: list[bool] = []

    async def _loop(**kwargs: Any) -> ChatResponse:
        async def call(name: str, **arguments: Any) -> str:
            result = await kwargs["executor"].execute_tool(ToolCall(id="c", name=name, arguments=arguments))
            return str(result.content)

        await script({t.name for t in kwargs["tools"] or []}, call)
        ran.append(True)
        return ChatResponse(content="done", model="fake-model")

    _stub_turn(monkeypatch)
    monkeypatch.setattr(nova_engine, "NOVA_HUNTING_AVAILABLE", False)
    monkeypatch.setattr("app.services.agent_chat.run_agent_loop", _loop)
    monkeypatch.setattr(
        "app.services.agent_chat.enforce_agentic_quota_ex", AsyncMock(return_value=(None, True)), raising=False
    )
    task_id = uuid.uuid4()
    metadata = run["extra_metadata"]
    with wi_service.claims_held_by_background_task(task_id), work_item_run.running_for_item(metadata):
        await run_agent_chat(
            session,
            run["user_id"],
            agent,
            [],
            run["task_description"],
            prebuilt_llm=(SimpleNamespace(provider_name="fake"), "fake-model"),
            session_run_item_id=work_item_run.item_of_run(metadata),
        )
    assert ran, "the turn never reached the model"
    await work_item_run.settle_item_run(metadata, run_ids=(str(task_id),), answer=json.dumps(_NOTICE))


@pytest.mark.asyncio
async def test_an_owner_without_the_tools_applies_the_answer_of_its_item_only(
    monkeypatch: pytest.MonkeyPatch, started: list[dict[str, Any]]
) -> None:
    async with _database() as db, db.sessions() as session:
        filer = await _make_user(session, email="filer@example.com")
        # The person who answers holds nothing on the item's workspace: only the decision waits for them.
        decider = await _make_user(session, email="decider@example.com")
        agent = _desk(filer)
        space = Workspace(id=uuid.uuid4(), name="Loop", slug="loop", user_id=filer.id)
        session.add_all([agent, space])
        await session.flush()
        item = _asked(filer, agent, "gate")
        item.workspace_id = space.id
        item.waits_for_user_id = decider.id
        other = _row(filer, title="other", owner_agent_id=agent.id, status="open", description="x")
        session.add_all([item, other])
        await session.commit()
        item_id, other_id = str(item.id), str(other.id)

        view = await wi_service.answer_work_item(
            item_id,
            user_id=str(decider.id),
            option="ship",
            answered_by="Decider",
            writer=person_writer(is_admin=False),
        )
        assert view is not None
        [run] = started
        assert run["user_id"] == str(decider.id)
        # The run is told the option chosen and when, so it never infers the answer from a case history.
        await session.refresh(item)
        assert 'option "ship"' in run["task_description"]
        assert item.payload["answer"]["answered_at"] in run["task_description"]

        async def script(tools: set[str], call: Any) -> None:
            assert set(work_item_run.ITEM_TOOLS) <= tools
            # Only the item's own tools: the agent's surface is not widened to the whole suite.
            assert not tools & {"create_work_item", "list_work_items", "delegate_to_assignment"}
            for name in work_item_run.ITEM_TOOLS:
                assert "only. Nothing was read or written" in await call(name, work_item_id=other_id, note="n")
            assert "Claimed work item" in await call("claim_work_item", work_item_id=item_id)
            assert '"ship"' in await call("get_work_item", work_item_id=item_id)
            assert "Updated work item" in await call("update_work_item", work_item_id=item_id, note="read back")
            assert "marked done" in await call("complete_work_item", work_item_id=item_id, result="Applied.")

        await _run(monkeypatch, session, agent, run, script)
        async with db.sessions() as check:
            done = await check.get(WorkItem, item.id)
            untouched = await check.get(WorkItem, other.id)
            assert done is not None and untouched is not None
            assert done.status == "done" and untouched.status == "open" and untouched.claimed_by_agent_id is None
            # What the run reported, the unsent notice included, is on the item the person reads.
            assert (done.result or "").startswith("Applied.")
            assert "Rule 784 is gone" in done.result and "- sent: no" in done.result


@pytest.mark.asyncio
async def test_a_recheck_run_gets_the_same_tools_and_a_second_run_loses_the_claim(
    monkeypatch: pytest.MonkeyPatch, started: list[dict[str, Any]]
) -> None:
    async with _database() as db, db.sessions() as session:
        person = await _make_user(session, email="recheck@example.com")
        # Its own allow list leaves the claim out of the group it carries.
        agent = _desk(
            person, builtin_tool_ids=["coordination"], builtin_allowed_tools={"coordination": ["get_work_item"]}
        )
        session.add(agent)
        await session.flush()
        item = _row(person, title="stale", owner_agent_id=agent.id, status="open", description="x")
        other = _row(person, title="other", owner_agent_id=agent.id, status="open", description="x")
        session.add_all([item, other])
        await session.commit()
        item_id, other_id = str(item.id), str(other.id)
        sent = await wi_service.ask_work_item(
            item_id, user_id=str(person.id), action="recheck", writer=person_writer(is_admin=False)
        )
        assert sent is not None and sent["via"] == "run"
        [run] = started

        async def first(tools: set[str], call: Any) -> None:
            assert set(work_item_run.ITEM_TOOLS) <= tools
            assert "Nothing was read or written" in await call("claim_work_item", work_item_id=other_id)
            assert "Claimed work item" in await call("claim_work_item", work_item_id=item_id)

        async def second(_tools: set[str], call: Any) -> None:
            assert "Could not claim" in await call("claim_work_item", work_item_id=item_id)

        await _run(monkeypatch, session, agent, run, first)
        monkeypatch.setattr(wi_service, "_take_over_ended_claim", AsyncMock(return_value=False))
        await _run(monkeypatch, session, agent, run, second)


@pytest.mark.asyncio
async def test_a_denied_tool_starts_no_run_and_the_reason_is_named(started: list[dict[str, Any]]) -> None:
    async with _database() as db, db.sessions() as session:
        person = await _make_user(session, email="denied@example.com")
        agent = _desk(person, tool_deny_list=["complete_work_item"])
        session.add(agent)
        await session.flush()
        item = _asked(person, agent, "gate")
        plain = _row(person, title="plain", owner_agent_id=agent.id, status="open", description="x")
        session.add_all([item, plain])
        await session.commit()
        writer = person_writer(is_admin=False)
        view = await wi_service.answer_work_item(str(item.id), user_id=str(person.id), option="ship", writer=writer)
        assert view is not None
        assert view["answer_warning"] == consumers.OWNER_TOOLS_DENIED and view["answer_warning_agent"] == agent.name
        assert "is denied the tools" in view["description"]
        with pytest.raises(wi_service.WorkItemAskRefusedError, match="is denied the tools"):
            await wi_service.ask_work_item(str(plain.id), user_id=str(person.id), action="recheck", writer=writer)
        assert started == []


async def _answered(session: Any, attempts: int) -> tuple[Any, Any]:
    person = await _make_user(session, email=f"{uuid.uuid4().hex[:8]}@example.com")
    agent = _desk(person)
    session.add(agent)
    await session.flush()
    old = datetime.now(UTC) - timedelta(hours=1)
    answer = {
        "answered_at": old.isoformat(),
        "option": "ship",
        "unapplied": False,
        "by_user_id": str(person.id),
        "fallback": {"attempts": attempts, "started_at": old.isoformat()},
    }
    item = _row(
        person,
        title="gate",
        owner_agent_id=agent.id,
        status="open",
        description="ANSWERED by Sam: [ship]",
        payload={"answer": answer},
        last_activity_at=old,
    )
    session.add(item)
    await session.commit()
    return agent, item


@pytest.mark.asyncio
async def test_used_attempts_are_an_owner_finding_naming_the_item(started: list[dict[str, Any]]) -> None:
    from app.services import fleet_health_signals as signals

    async with _database() as db, db.sessions() as session:
        _agent, item = await _answered(session, consumers.FALLBACK_MAX_ATTEMPTS)
        now = datetime.now(UTC)
        unapplied, queued = await signals._answered_unapplied(session, WorkItem.id == item.id, now)
        stopped = await signals._stopped_answers(session, unapplied)
        [finding] = signals.answered_findings([w for w in unapplied if w not in stopped], queued, stopped)
        assert finding.kind == "answered_decision_stopped" and finding.fix == signals.FIX_OWNER
        assert finding.evidence == [str(item.id)]
        assert "applied by the platform" not in f"{finding.summary} {finding.advice}".lower()
        await signals.apply_safe_fixes(SimpleNamespace(findings=[finding]))  # type: ignore[arg-type]
        await session.refresh(item)
        assert started == []
        assert item.payload["answer"]["fallback"]["stopped"] == consumers.STOPPED_ATTEMPTS
        assert item.description.splitlines()[0] == "ANSWERED by Sam: [ship]"
        assert "was started 3 times for this answer and did not complete this item" in item.description


@pytest.mark.asyncio
async def test_a_change_recorded_for_the_decision_starts_no_further_run(started: list[dict[str, Any]]) -> None:
    from app.models.ctem_case import CtemCase
    from app.models.organization import Organization
    from app.services.ctem.cases import case_status as ctem_case_status
    from app.services.ctem.cases import change_record

    async with _database() as db, db.sessions() as session:
        _agent, item = await _answered(session, 1)
        # Nothing recorded yet: the answer may still be tried again.
        assert await consumers.change_recorded(session, item.id, item.payload["answer"]) is False
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        case = CtemCase(organization_id=org.id, title="Fix", remediation_kind="config", keys=["k"], state="remediating")
        session.add(case)
        await session.flush()
        change = {"integration": "Splunk", "kind": "detection_rule", "pushed": "T1059", "ids": ["7"], "rollback": "x"}
        metadata = {"origin": work_item_run.ANSWER_ORIGIN, "work_item_id": str(item.id)}
        with work_item_run.running_for_item(metadata), pytest.MonkeyPatch.context() as patch:
            patch.setattr(ctem_case_status, "after_applied_change", lambda *_a, **_k: None)
            change_record.record_applied_change(session, case, change)
        await session.commit()
        event = (
            await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.kind == "applied_change"))
        ).scalar_one()
        assert json.loads(event.evidence or "{}")["decision_item_id"] == str(item.id)

        out = await consumers.apply_unapplied_answers(item_ids=[item.id])
        await session.refresh(item)
        assert out["started"] == [] and out["replayed"] == [] and started == []
        assert item.payload["answer"]["fallback"]["stopped"] == consumers.STOPPED_RECORDED


@pytest.mark.asyncio
async def test_a_reminder_reaches_the_decision_of_every_seeded_agent_that_files_one() -> None:
    from app.agents.builtin_agents import BUILTIN_AGENTS
    from app.agents.gate_answered import GATE_REMINDER_PREFIX
    from app.services.builtin_tools import build_work_item_tools

    async with _database() as db, db.sessions() as session:
        person = await _make_user(session, email="reminder@example.com")
        # A decision's owner is the agent that files it: any holder of the CTEM tools or of the work-item suite.
        filers = {
            str(seed["slug"])
            for seed in BUILTIN_AGENTS
            if {"ctem", "coordination", "work_items"} & set(seed.get("builtin_tool_ids") or [])
        }
        assert "ctem-remediation-coordinator" in filers
        loop = _desk(person, name="Loop")
        desks = [_desk(person, name=slug) for slug in sorted(filers)]
        session.add_all([loop, *desks])
        await session.flush()
        decisions = [_asked(person, desk, f"gate-{desk.name}") for desk in desks]
        session.add_all(decisions)
        await session.commit()
        definitions, executor = build_work_item_tools(
            session, str(person.id), str(loop.id), is_company_managed=False, company_managed_agent=True
        )
        assert definitions
        for desk, decision in zip(desks, decisions, strict=True):
            arguments = {
                "title": f"Remind {desk.name}",
                "owner_agent_id": str(desk.id),
                "correlation_key": f"{GATE_REMINDER_PREFIX}{uuid.uuid4()}:{decision.id}",
            }
            answer = await executor.execute_tool(ToolCall(id="c", name="create_work_item", arguments=arguments))
            assert "the platform wrote it on the decision item" in str(answer.content), desk.name
            await session.refresh(decision)
            assert "REMINDER from the CTEM loop" in (decision.description or ""), desk.name
            assert decision.needs_human is True and decision.status == "blocked"

        # Another agent's decision is never written on through a reminder naming this owner.
        foreign = _asked(person, loop, "foreign")
        session.add(foreign)
        await session.commit()
        arguments["correlation_key"] = f"{GATE_REMINDER_PREFIX}{uuid.uuid4()}:{foreign.id}"
        await executor.execute_tool(ToolCall(id="c", name="create_work_item", arguments=arguments))
        await session.refresh(foreign)
        assert "REMINDER" not in (foreign.description or "")


@pytest.mark.asyncio
async def test_an_item_read_but_not_writable_is_said_read_only() -> None:
    from app.services.builtin_tools import build_work_item_tools

    async with _database() as db, db.sessions() as session:
        person = await _make_user(session, email="reader@example.com")
        owner, reader = _desk(person, name="Owner"), _desk(person, name="Reader")
        space = Workspace(id=uuid.uuid4(), name="Loop", slug="loop", user_id=person.id)
        session.add_all([owner, reader, space])
        await session.flush()
        item = _row(person, title="gate", owner_agent_id=owner.id, status="open", description="x")
        item.workspace_id = space.id
        session.add(item)
        await session.commit()
        # A company-managed run with no person, acting for an administrator: it reads every live workspace.
        _defs, executor = build_work_item_tools(
            session, "", str(reader.id), is_company_managed=True, company_managed_agent=True, acting_admin=True
        )
        for name in ("claim_work_item", "complete_work_item"):
            answer = await executor.execute_tool(ToolCall(id="c", name=name, arguments={"work_item_id": str(item.id)}))
            assert "is read-only for this run" in str(answer.content), name


def test_the_write_grant_is_for_the_agents_own_item() -> None:
    assert wi_service._run_item_tiers(agent_writer(is_company_managed=True, agent_id=uuid.uuid4())) == []
    granted = agent_writer(is_company_managed=True, agent_id=uuid.uuid4(), run_item_id=uuid.uuid4())
    [tier] = wi_service._run_item_tiers(granted)
    assert "owner_agent_id" in str(tier) and "work_items.id" in str(tier)
