"""One hunt commission per threat, whichever desk asks (#6023).

The PIR Desk Orchestrator and the CTEM Threat Relevance Analyst both delegate a
hunt for the same threat to the OpenCTI Threat Hunt Creator. The #4957 lock lived
inside the PIR desk alone, so the two desks raced and two packages landed in one
draft. ``spawn_background_task`` now takes a ``commission_key``: a task of the same
user on the same target holding it answers, and nothing is spawned. The check and
the insert run under one advisory lock, so two callers in the same second converge.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.builtin_tools.handover import (
    COMMISSION_KEY_PROPERTY,
    build_sub_agent_tools,
    commission_taken_text,
)
from app.services.sub_agent import CommissionTakenError, normalize_commission_key

_PERSONAS = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data" / "agent_persona"


def _persona(slug: str) -> str:
    return (_PERSONAS / f"{slug}.md").read_text(encoding="utf-8")


def _agent(name: str = "OpenCTI Threat Hunt Creator") -> MagicMock:
    agent = MagicMock()
    agent.id = uuid.uuid4()
    agent.name = name
    agent.slug = "opencti-threat-hunt-creator"
    agent.enabled = True
    agent.accept_caller_output_format = False
    return agent


def test_commission_key_is_normalised() -> None:
    assert normalize_commission_key("  Hunt:Indicator--ABC   case:1 ") == "hunt:indicator--abc case:1"
    assert normalize_commission_key(None) == ""
    assert normalize_commission_key(42) == ""
    assert len(normalize_commission_key("x" * 500)) == 200


def test_the_refusal_names_the_holder_and_never_reads_as_a_spawn() -> None:
    taken = CommissionTakenError("hunt:malware--1", "11111111-2222-3333-4444-555555555555", "running", "p")
    text = commission_taken_text(taken, "OpenCTI Threat\nHunt Creator", mine=False)
    first = text.splitlines()[0]
    assert first.startswith("Not spawned:")
    assert "spawned successfully" not in text
    assert "Existing task ID: 11111111-2222-3333-4444-555555555555" in text
    assert "another agent" in first
    assert "get_task_result(11111111-2222-3333-4444-555555555555)" in text
    assert "you spawned" in commission_taken_text(taken, "X", mine=True)


@pytest.mark.asyncio
async def test_spawn_passes_the_key_and_answers_the_holder() -> None:
    target = _agent()
    parent_id = str(uuid.uuid4())
    result = build_sub_agent_tools(
        MagicMock(),
        user_id=str(uuid.uuid4()),
        parent_agent_id=parent_id,
        handover_agents=[target],
        conversation_id=str(uuid.uuid4()),
    )
    assert result is not None
    definitions, executor = result
    spawn_def = next(d for d in definitions if d.name == "spawn_background_task")
    assert spawn_def.input_schema["properties"]["commission_key"] is COMMISSION_KEY_PROPERTY
    assert "commission_key" not in spawn_def.input_schema["required"]
    spawn = executor._handlers["spawn_background_task"]

    holder = "99999999-8888-7777-6666-555555555555"
    create = AsyncMock(side_effect=CommissionTakenError("hunt:malware--1", holder, "running", "another"))
    with (
        patch("app.services.sub_agent.count_active_sub_agent_executions", new=AsyncMock(return_value=0)),
        patch("app.services.sub_agent.create_sub_agent_task", new=create),
    ):
        answer = str(await spawn(str(target.id), "hunt it", commission_key="hunt:malware--1"))
    assert answer.startswith("Not spawned:")
    assert holder in answer
    assert create.call_args.kwargs["commission_key"] == "hunt:malware--1"

    # No key: the spawn is unchanged.
    fake = SimpleNamespace(id=uuid.uuid4(), status="pending")
    create = AsyncMock(return_value=fake)
    with (
        patch("app.services.sub_agent.count_active_sub_agent_executions", new=AsyncMock(return_value=0)),
        patch("app.services.sub_agent.create_sub_agent_task", new=create),
    ):
        answer = str(await spawn(str(target.id), "hunt it"))
    assert "spawned successfully" in answer
    assert create.call_args.kwargs["commission_key"] == ""


def test_both_desks_commission_under_one_key_and_the_creator_rechecks() -> None:
    analyst = _persona("ctem-threat-relevance-analyst")
    desk = _persona("opencti-pir-desk-orchestrator")
    creator = _persona("opencti-threat-hunt-creator")
    for text in (analyst, desk):
        assert "`commission_key` `hunt:` followed by the" in text
        assert "Not spawned: commission ... is already held" in text
    # The analyst names the PIR desk and the desk names the analyst: one key for both.
    assert "PIR desk commissions under the same key" in analyst
    assert "Threat Relevance Analyst commissions under the same key" in desk
    # The Hunt Creator looks again right before the container write.
    assert "Run this lookup again immediately before `create_opencti_container`" in creator


@pytest.mark.integration
@pytest.mark.asyncio
async def test_two_desks_commissioning_one_hunt_in_the_same_second_get_one_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import select, update

    import app.models  # noqa: F401 - register every mapper on Base.metadata
    from app.models.agent import Agent
    from app.models.sub_agent_task import SubAgentTask
    from app.models.user import User
    from app.services import sub_agent
    from tests.scratch_database import ALL_TABLES, scratch_database

    monkeypatch.setattr("app.services.orchestration_engine.notify_orchestration_wake", AsyncMock())
    monkeypatch.setattr("app.services.delegation.log_delegation", AsyncMock())
    monkeypatch.setattr(sub_agent, "publish_task_event", AsyncMock())

    async with scratch_database("hunt_commission", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            user = User(email="hunt@test.local", full_name="Hunt", hashed_password="x")
            other = User(email="other@test.local", full_name="Other", hashed_password="x")
            session.add_all([user, other])
            await session.flush()
            desk = Agent(name="PIR Desk Orchestrator", user_id=user.id)
            analyst = Agent(name="Threat Relevance Analyst", user_id=user.id)
            creator = Agent(name="OpenCTI Threat Hunt Creator", user_id=user.id)
            session.add_all([desk, analyst, creator])
            await session.commit()

        async def _commission(
            parent: Agent, key: str, owner: User | None = None
        ) -> SubAgentTask | sub_agent.CommissionTakenError | None:
            try:
                return await sub_agent.create_sub_agent_task(
                    None,  # type: ignore[arg-type]  # the session is the task's own
                    user_id=str((owner or user).id),
                    parent_agent_id=str(parent.id),
                    target_agent_id=str(creator.id),
                    task_description="hunt package",
                    commission_key=key,
                )
            except sub_agent.CommissionTakenError as taken:
                return taken

        # Race 1: both desks in the same second, one draft: exactly one task.
        first, second = await asyncio.gather(
            _commission(desk, "hunt:malware--1"), _commission(analyst, "Hunt:Malware--1 ")
        )
        created = [r for r in (first, second) if isinstance(r, SubAgentTask)]
        refused = [r for r in (first, second) if isinstance(r, sub_agent.CommissionTakenError)]
        assert len(created) == 1 and len(refused) == 1
        assert refused[0].task_id == str(created[0].id)
        async with db.sessions() as session:
            rows = (
                (await session.execute(select(SubAgentTask).where(SubAgentTask.target_agent_id == creator.id)))
                .scalars()
                .all()
            )
            assert len(rows) == 1
            assert rows[0].metadata_json["commission_key"] == "hunt:malware--1"

        # Race 2: a later commission after the first finished (minutes later, a
        # second draft) still joins it instead of making a second package.
        async with db.sessions() as session:
            await session.execute(
                update(SubAgentTask).where(SubAgentTask.id == created[0].id).values(status="completed")
            )
            await session.commit()
        late = await _commission(analyst, "hunt:malware--1")
        assert isinstance(late, sub_agent.CommissionTakenError)
        assert late.task_id == str(created[0].id)

        # Another threat, or another user, is its own commission.
        assert isinstance(await _commission(analyst, "hunt:malware--2"), SubAgentTask)
        assert isinstance(await _commission(analyst, "hunt:malware--1", owner=other), SubAgentTask)

        # A failed hunt frees the key: the work was not done.
        async with db.sessions() as session:
            await session.execute(update(SubAgentTask).where(SubAgentTask.id == created[0].id).values(status="failed"))
            await session.commit()
        assert isinstance(await _commission(desk, "hunt:malware--1"), SubAgentTask)

        # No key: unchanged, every spawn creates.
        assert isinstance(await _commission(desk, ""), SubAgentTask)
        assert isinstance(await _commission(desk, ""), SubAgentTask)
