"""The run state: what an evaluated agent runs with beyond its pinned versions (#3275).

It is folded into every Full Loop and ``skip_llm`` fingerprint and stored on the
run. Each surface it reads is changed between two reuse-on runs launched through
the Run route on PostgreSQL: the second run executes, and its record shows the
change. Two runs with nothing changed in between still share their answer.
"""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - register model metadata
from app.api.v1 import evaluations as evaluations_api
from app.api.v1.schemas.evaluation import ReplayRunRequest, TriggerEvaluationRequest
from app.models.agent import Agent
from app.models.agent_skill import AgentSkill
from app.models.agent_skill_resource import AgentSkillResource
from app.models.dataset import Dataset, DatasetEntry, EvaluationDataset
from app.models.evaluation import Evaluation, EvaluationAgent, EvaluationResult, EvaluationRun
from app.models.general_assistant_config import GeneralAssistantConfig
from app.models.knowledge_base import KnowledgeBase
from app.models.platform_settings import PlatformSettings
from app.models.prompt import Prompt
from app.models.user import User
from app.services import evaluation_engine as ee
from app.services.evaluation.fingerprint import compute_input_fingerprint
from app.services.evaluation.overrides import EvaluationOverrides
from app.services.evaluation.run_state import (
    FINGERPRINTED_COLUMNS,
    NOT_AFFECTING_COLUMNS,
    PENDING_COLUMNS,
    RUN_STATE_COLUMNS,
    load_agent_run_state,
)
from app.services.prompt_versioning import create_prompt_version
from app.services.skill_versioning import create_skill_version
from tests.evaluation_database import _stub_audit_and_groups  # noqa: F401 - autouse fixture
from tests.evaluation_helpers import seed_provider
from tests.scratch_database import ALL_TABLES, scratch_database

# ── The column tripwire ──────────────────────────────────────────────────────

_CLASSIFIED = {
    "run state": set(RUN_STATE_COLUMNS),
    "fingerprinted": set(FINGERPRINTED_COLUMNS),
    "pending": set(PENDING_COLUMNS),
    "not affecting": set(NOT_AFFECTING_COLUMNS),
}


def test_every_agent_column_is_read_by_the_run_state_or_declared():
    """A new ``Agent`` column fails here until it is read by the run state, or
    declared as fingerprinted elsewhere, pending, or not affecting the answer."""
    columns = {column.key for column in Agent.__table__.columns}
    classified = set().union(*_CLASSIFIED.values())

    assert columns - classified == set(), "classify these Agent columns in app/services/evaluation/run_state.py"
    assert classified - columns == set(), "these names are not Agent columns any more"


def test_no_agent_column_is_in_two_lists():
    lists = list(_CLASSIFIED.items())
    for index, (name, columns) in enumerate(lists):
        for other, other_columns in lists[index + 1 :]:
            assert columns & other_columns == set(), f"in both {name} and {other}"


# ── The fingerprint ──────────────────────────────────────────────────────────

_STATE = {"agent": {"name": "Agent"}, "output_format": "plain_text"}


def _fingerprint(mode: str, run_state: dict | None) -> str:
    return compute_input_fingerprint(
        agent_id="a", model_id="m", execution_mode=mode, entry_input="Go.", run_state=run_state
    )


@pytest.mark.parametrize("mode", ["full_loop", "skip_llm"])
def test_the_run_state_is_folded_into_a_full_loop_and_a_pipeline_fingerprint(mode):
    assert _fingerprint(mode, _STATE) != _fingerprint(mode, {**_STATE, "output_format": "html"})
    assert _fingerprint(mode, _STATE) == _fingerprint(mode, dict(reversed(list(_STATE.items()))))


def test_llm_only_and_a_subject_without_a_run_state_keep_their_fingerprint():
    assert _fingerprint("llm_only", _STATE) == _fingerprint("llm_only", None)
    assert _fingerprint("full_loop", None) == compute_input_fingerprint(
        agent_id="a", model_id="m", execution_mode="full_loop", entry_input="Go."
    )


# ── Through the Run route, on PostgreSQL ─────────────────────────────────────


@pytest.fixture(autouse=True)
def _quiet_launches(monkeypatch):
    async def _no_wake():
        return None

    monkeypatch.setattr("app.services.orchestration_engine.notify_orchestration_wake", _no_wake)


@contextlib.asynccontextmanager
async def _evaluated_agent(
    monkeypatch,
    *,
    agent_fields: dict | None = None,
    evaluation_fields: dict | None = None,
    versioned_skill: bool = True,
    versioned_prompts: bool = False,
):
    """A reuse-on Full Loop evaluation of one entry, on an agent with a pinned
    skill, two prompts and a knowledge base.

    Yields ``run()``, which launches a run through the Run route, executes it and
    returns ``(result, run)``, ``change(fn)``, which applies ``fn(session, ids)`` and
    commits, and ``agent_calls``, the entries the agent actually answered.
    """
    from app.core.database import json_serializer

    agent_calls: list[str] = []

    async def _agent(_db, _agent, _model_id, input_prompt, *_args, **_kwargs):
        agent_calls.append(input_prompt)
        return "MARKER", [], None, [], []

    async def _judge(*_args, **_kwargs):
        return {
            "score": 80.0,
            "sub_scores": {k: 80 for k in ee.SUB_SCORE_WEIGHTS},
            "evaluator_reasoning": "ok",
            "is_judge_failure": False,
        }

    async def _nothing(*_args, **_kwargs):
        return None

    async def _no_price_rows(_db, _model_id):
        return []

    monkeypatch.setattr(ee, "_execute_agent_full_loop", _agent)
    monkeypatch.setattr(ee, "_build_evaluation_integration_tools", _nothing)
    monkeypatch.setattr(ee, "score_result", _judge)
    monkeypatch.setattr(ee, "_build_run_price_rows", _no_price_rows)

    async with scratch_database("runstate", tables=ALL_TABLES, extensions=("vector",), stub_worker_queue=True) as db:
        db.engine.dialect._json_serializer = json_serializer
        sm = db.sessions
        async with sm() as s:
            owner = User(email=f"o-{uuid.uuid4().hex[:8]}@x.io", full_name="Owner", hashed_password="x", role="admin")
            other = User(email=f"u-{uuid.uuid4().hex[:8]}@x.io", full_name="Other", hashed_password="x", role="user")
            s.add_all([owner, other])
            await s.flush()
            await seed_provider(s, ["model-a"])
            skill = AgentSkill(user_id=owner.id, name="marker", description="Says the marker", content="BRAVO-1")
            first, second = (
                Prompt(user_id=owner.id, name="First", description="one", content="1"),
                Prompt(user_id=owner.id, name="Second", description="two", content="2"),
            )
            kb = KnowledgeBase(name="Policies", description="The policies", user_id=owner.id)
            second_kb = KnowledgeBase(name="Runbooks", description="The runbooks", user_id=owner.id)
            s.add_all([skill, first, second, kb, second_kb])
            await s.flush()
            if versioned_skill:
                await create_skill_version(s, skill, author_id=owner.id)
            if versioned_prompts:
                for prompt in (first, second):
                    await create_prompt_version(s, prompt_id=prompt.id, content=prompt.content, author_id=owner.id)
            agent = Agent(
                user_id=owner.id,
                name="Agent",
                description="Evaluated",
                slug=f"a-{uuid.uuid4().hex[:6]}",
                skill_ids=[str(skill.id)],
                skill_load_modes={str(skill.id): "always"},
                prompt_ids=[str(first.id), str(second.id)],
                knowledge_base_ids=[str(kb.id), str(second_kb.id)],
                **(agent_fields or {}),
            )
            evaluation = Evaluation(
                name=f"E-{uuid.uuid4().hex[:8]}",
                user_id=owner.id,
                family="PROSE",
                execution_mode="full_loop",
                reuse_default="on",
                model_ids=["model-a"],
                **(evaluation_fields or {}),
            )
            dataset = Dataset(name="ds", family="PROSE")
            s.add_all([agent, evaluation, dataset])
            await s.flush()
            s.add(EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id))
            s.add(EvaluationDataset(evaluation_id=evaluation.id, dataset_id=dataset.id, position=0))
            s.add(DatasetEntry(dataset_id=dataset.id, position=0, input_prompt="Go.", expected_answer="MARKER"))
            await s.commit()
            ids = SimpleNamespace(
                owner=owner.id,
                other=other.id,
                agent=agent.id,
                skill=skill.id,
                prompts=[first.id, second.id],
                kb=kb.id,
                second_kb=second_kb.id,
                evaluation=evaluation.id,
            )

        async def _execute(run_id: object) -> tuple[EvaluationResult, EvaluationRun]:
            async with sm() as s:
                await ee.execute_evaluation_run(s, str(run_id))
            async with sm() as s:
                run = await s.get(EvaluationRun, uuid.UUID(str(run_id)))
                result = (
                    await s.execute(select(EvaluationResult).where(EvaluationResult.run_id == run.id))
                ).scalar_one()
                return result, run

        async def _run() -> tuple[EvaluationResult, EvaluationRun]:
            async with sm() as s:
                [created] = await evaluations_api.trigger_evaluation(
                    evaluation_id=str(ids.evaluation),
                    body=TriggerEvaluationRequest(reuse="on"),
                    user=await s.get(User, ids.owner),
                    db=s,
                )
            return await _execute(created["id"])

        async def _replay(run_id: uuid.UUID) -> tuple[EvaluationResult, EvaluationRun]:
            async with sm() as s:
                created = await evaluations_api.replay_run(
                    run_id=str(run_id), body=ReplayRunRequest(reuse="on"), user=await s.get(User, ids.owner), db=s
                )
            return await _execute(created["id"])

        async def _change(fn: Callable[[Any, SimpleNamespace], Awaitable[None]]) -> None:
            async with sm() as s:
                await fn(s, ids)
                await s.commit()

        async def _get_run(run_id: uuid.UUID) -> dict:
            async with sm() as s:
                return await evaluations_api.get_run(run_id=str(run_id), user=await s.get(User, ids.owner), db=s)

        async def _state(overrides: dict) -> dict:
            async with sm() as s:
                return await load_agent_run_state(
                    s, await s.get(Agent, ids.agent), EvaluationOverrides.of(overrides, evaluation_mode=True)
                )

        yield SimpleNamespace(
            run=_run,
            replay=_replay,
            change=_change,
            get_run=_get_run,
            state=_state,
            sessions=sm,
            agent_calls=agent_calls,
            ids=ids,
        )


async def _agent(s, ids) -> Agent:
    return await s.get(Agent, ids.agent)


async def _skill(s, ids) -> AgentSkill:
    return await s.get(AgentSkill, ids.skill)


async def _edit_skill(s, ids, **fields) -> None:
    """A skill edit as the skill route writes it: the row, then a new version."""
    skill = await _skill(s, ids)
    for name, value in fields.items():
        setattr(skill, name, value)
    await s.flush()
    await create_skill_version(s, skill, author_id=ids.owner)


def _set(row, **fields) -> None:
    for name, value in fields.items():
        setattr(row, name, value)


async def _add_resource(s, ids) -> None:
    body = b"# Reference"
    s.add(
        AgentSkillResource(
            skill_id=ids.skill,
            path="reference.md",
            content=body,
            size=len(body),
            sha256=hashlib.sha256(body).hexdigest(),
        )
    )


async def _platform_reasoning_effort(s, _ids) -> None:
    settings = (await s.execute(select(PlatformSettings).limit(1))).scalar_one_or_none()
    if settings is None:
        settings = PlatformSettings()
        s.add(settings)
    settings.default_reasoning_effort = "high" if settings.default_reasoning_effort != "high" else "low"


async def _platform_max_iterations(s, _ids) -> None:
    config = (await s.execute(select(GeneralAssistantConfig).limit(1))).scalar_one_or_none()
    if config is None:
        config = GeneralAssistantConfig()
        s.add(config)
    config.max_iterations = 77


def _skills(state: dict) -> list[dict]:
    return state["skills"]


def _kb(state: dict) -> dict:
    return state["knowledge_bases"][0]


# Each surface: its change, and what the second run's record shows.
_SURFACES: dict[str, tuple[Callable[[Any, SimpleNamespace], Awaitable[None]], Callable[[dict], object]]] = {
    "skill content": (
        lambda s, ids: _edit_skill(s, ids, content="BRAVO-2"),
        lambda state: _skills(state)[0]["version"],
    ),
    "skill name": (lambda s, ids: _edit_skill(s, ids, name="marker-2"), lambda state: _skills(state)[0]["digest"]),
    "skill description": (
        lambda s, ids: _edit_skill(s, ids, description="Says another marker"),
        lambda state: _skills(state)[0]["digest"],
    ),
    "skill compatibility": (
        lambda s, ids: _edit_skill(s, ids, compatibility="Needs nothing"),
        lambda state: _skills(state)[0]["digest"],
    ),
    "skill resource": (_add_resource, lambda state: _skills(state)[0]["resources"]),
    "skill disabled": (lambda s, ids: _disable_skill(s, ids), _skills),
    "skill detached": (lambda s, ids: _set_agent(s, ids, skill_ids=[], skill_load_modes=None), _skills),
    "skill load mode": (
        lambda s, ids: _set_agent(s, ids, skill_load_modes=None),
        lambda state: _skills(state)[0]["load_mode"],
    ),
    "output format": (
        lambda s, ids: _set_agent(s, ids, output_format="plain_text"),
        lambda state: state.get("output_format"),
    ),
    "agent name": (lambda s, ids: _set_agent(s, ids, name="Renamed"), lambda state: state["agent"]["name"]),
    "agent description": (
        lambda s, ids: _set_agent(s, ids, description="Changed"),
        lambda state: state["agent"]["description"],
    ),
    "prompt name": (lambda s, ids: _set_prompt(s, ids, name="Premier"), lambda state: state["prompts"][0]["name"]),
    "prompt description": (
        lambda s, ids: _set_prompt(s, ids, description="un"),
        lambda state: state["prompts"][0]["description"],
    ),
    "prompt content sent live": (
        lambda s, ids: _set_prompt(s, ids, content="one, edited"),
        lambda state: state["prompts"][0]["content_digest"],
    ),
    "knowledge base name": (lambda s, ids: _set_kb(s, ids, name="Rules"), lambda state: _kb(state)["name"]),
    "knowledge base description": (
        lambda s, ids: _set_kb(s, ids, description="The rules"),
        lambda state: _kb(state)["description"],
    ),
    "knowledge base write grant": (
        lambda s, ids: _set_agent(s, ids, knowledge_base_permissions={str(ids.kb): "write"}),
        lambda state: _kb(state)["write_grant"],
    ),
    "config": (
        lambda s, ids: _set_agent(s, ids, config={"finalize_on_builtin_tool": True}),
        lambda state: state["config"],
    ),
    "budget": (lambda s, ids: _set_agent(s, ids, budget_config={"max_cost_usd": 1.0}), lambda state: state["budget"]),
    "platform reasoning effort": (_platform_reasoning_effort, lambda state: state["reasoning_effort"]),
    "platform max iterations": (_platform_max_iterations, lambda state: state["max_iterations"]),
    "organization context mode": (
        lambda s, ids: _set_agent(s, ids, organization_context_mode="off"),
        lambda state: state["organization_context"],
    ),
    # Shared back with the evaluation's owner, who must still see the agent to run it.
    "owner": (
        lambda s, ids: _set_agent(
            s,
            ids,
            user_id=ids.other,
            shared_user_ids=[str(ids.owner)],
            shared_user_permissions={str(ids.owner): "config"},
        ),
        lambda state: state["agent"]["user_id"],
    ),
    "company managed": (
        lambda s, ids: _set_agent(s, ids, is_company_managed=True),
        lambda state: state["agent"]["is_company_managed"],
    ),
    "built-in": (lambda s, ids: _set_agent(s, ids, is_builtin=True), lambda state: state["agent"]["is_builtin"]),
    "slug": (lambda s, ids: _set_agent(s, ids, slug="renamed-slug"), lambda state: state["agent"]["slug"]),
}


async def _set_agent(s, ids, **fields) -> None:
    _set(await _agent(s, ids), **fields)


async def _set_prompt(s, ids, **fields) -> None:
    _set(await s.get(Prompt, ids.prompts[0]), **fields)


async def _set_kb(s, ids, **fields) -> None:
    _set(await s.get(KnowledgeBase, ids.kb), **fields)


async def _disable_skill(s, ids) -> None:
    (await _skill(s, ids)).enabled = False


@pytest.mark.integration
async def test_two_runs_with_nothing_changed_share_the_answer_and_the_run_state(monkeypatch):
    async with _evaluated_agent(monkeypatch) as evaluation:
        first, first_run = await evaluation.run()
        second, second_run = await evaluation.run()

    assert not first.is_reused
    assert second.is_reused
    assert second.reused_from_result_id == first.id
    assert second.input_fingerprint == first.input_fingerprint
    assert second_run.run_state == first_run.run_state
    assert first_run.run_state["skills"][0]["version"] == 1
    assert evaluation.agent_calls == ["Go."]


@pytest.mark.integration
@pytest.mark.parametrize("surface", list(_SURFACES))
async def test_a_change_between_two_runs_executes_the_second_and_is_recorded(monkeypatch, surface):
    change, shown = _SURFACES[surface]
    async with _evaluated_agent(monkeypatch) as evaluation:
        _first, first_run = await evaluation.run()
        await evaluation.change(change)
        second, second_run = await evaluation.run()

    assert not second.is_reused, f"a {surface} change reused the earlier answer"
    assert evaluation.agent_calls == ["Go.", "Go."]
    assert shown(second_run.run_state) != shown(first_run.run_state)


@pytest.mark.integration
async def test_a_skill_edit_records_the_new_version_and_digest(monkeypatch):
    """Manual case 1: the record shows the skill version and digest the answer was produced under."""
    async with _evaluated_agent(monkeypatch) as evaluation:
        _first, first_run = await evaluation.run()
        await evaluation.change(lambda s, ids: _edit_skill(s, ids, content="BRAVO-2"))
        _second, second_run = await evaluation.run()

    [before], [after] = first_run.run_state["skills"], second_run.run_state["skills"]
    assert (before["version"], after["version"]) == (1, 2)
    assert before["digest"] != after["digest"]
    assert second_run.skill_versions == {after["id"]: 2}


@pytest.mark.integration
async def test_a_pipeline_agent_records_and_fingerprints_its_run_state(monkeypatch):
    """A ``skip_llm`` agent's run reads the run state too: its pipeline answers from the same agent."""
    async with _evaluated_agent(monkeypatch, agent_fields={"skip_llm": True}) as evaluation:
        _first, first_run = await evaluation.run()
        unchanged, _unchanged_run = await evaluation.run()
        await evaluation.change(lambda s, ids: _set_agent(s, ids, config={"finalize_on_builtin_tool": True}))
        changed, changed_run = await evaluation.run()

    assert first_run.execution_mode == "skip_llm"
    assert unchanged.is_reused
    assert not changed.is_reused
    assert changed_run.run_state["config"] == {"finalize_on_builtin_tool": True}


@pytest.mark.integration
async def test_an_edit_of_a_skill_with_no_version_executes_the_next_run(monkeypatch):
    """A skill with no version runs its live body: the digest, not a version number, sees the edit."""

    async def _edit_live(s, ids) -> None:
        (await _skill(s, ids)).content = "BRAVO-2"

    async with _evaluated_agent(monkeypatch, versioned_skill=False) as evaluation:
        _first, first_run = await evaluation.run()
        await evaluation.change(_edit_live)
        second, second_run = await evaluation.run()

    [before], [after] = first_run.run_state["skills"], second_run.run_state["skills"]
    assert not second.is_reused
    assert (before["version"], after["version"]) == (None, None)
    assert before["digest"] != after["digest"]


@pytest.mark.integration
async def test_a_content_lock_on_a_granted_knowledge_base_is_recorded(monkeypatch):
    """The ``[writable]`` tag and the write tools follow the knowledge base's lock, not only the grant."""

    async def _grant(s, ids) -> None:
        await _set_agent(s, ids, knowledge_base_permissions={str(ids.kb): "write"})

    async with _evaluated_agent(monkeypatch) as evaluation:
        await evaluation.change(_grant)
        _first, first_run = await evaluation.run()
        await evaluation.change(lambda s, ids: _set_kb(s, ids, is_read_only=True))
        second, second_run = await evaluation.run()

    assert not second.is_reused
    assert (_kb(first_run.run_state)["lock"], _kb(second_run.run_state)["lock"]) == (None, "read_only")


@pytest.mark.integration
async def test_the_approval_setting_counts_when_the_run_holds_tool_calls(monkeypatch):
    """``approve_tool_calls`` decides the gate of a run that holds tool calls for approval."""
    async with _evaluated_agent(monkeypatch, evaluation_fields={"require_tool_approval": True}) as evaluation:
        _first, first_run = await evaluation.run()
        await evaluation.change(lambda s, ids: _set_agent(s, ids, approve_tool_calls=True))
        second, second_run = await evaluation.run()

    assert not second.is_reused
    assert (first_run.run_state["approve_tool_calls"], second_run.run_state["approve_tool_calls"]) == (False, True)


@pytest.mark.integration
async def test_the_approval_setting_changes_nothing_when_the_run_holds_no_tool_calls(monkeypatch):
    """Without the gate the setting changes no answer: it is neither recorded nor a reason to execute again."""
    async with _evaluated_agent(monkeypatch) as evaluation:
        _first, first_run = await evaluation.run()
        await evaluation.change(lambda s, ids: _set_agent(s, ids, approve_tool_calls=True))
        second, _second_run = await evaluation.run()

    assert "approve_tool_calls" not in first_run.run_state
    assert second.is_reused


@pytest.mark.integration
async def test_a_replay_records_the_prompts_it_sends_not_the_ones_attached_now(monkeypatch):
    """A replay sends the prompts its source run pinned, so its record lists them,
    even once one is detached from the agent."""

    async def _detach_first(s, ids) -> None:
        await _set_agent(s, ids, prompt_ids=[str(ids.prompts[1])])

    async with _evaluated_agent(monkeypatch, versioned_prompts=True) as evaluation:
        _first, first_run = await evaluation.run()
        await evaluation.change(_detach_first)
        _replayed, replayed_run = await evaluation.replay(first_run.id)
        _fresh, fresh_run = await evaluation.run()

    assert [p["name"] for p in first_run.run_state["prompts"]] == ["First", "Second"]
    assert [p["name"] for p in replayed_run.run_state["prompts"]] == ["First", "Second"]
    assert [p["name"] for p in fresh_run.run_state["prompts"]] == ["Second"]


@pytest.mark.integration
async def test_the_run_route_returns_the_run_state(monkeypatch):
    async with _evaluated_agent(monkeypatch) as evaluation:
        _result, run = await evaluation.run()
        served = await evaluation.get_run(run.id)

    assert run.run_state["agent"]["name"] == "Agent"
    assert served["run_state"] == run.run_state


# ── What the prompt carries beyond the agent row ─────────────────────────────


async def _organization(s, name: str) -> None:
    from app.models.organization import Organization
    from app.models.organization_profile import OrganizationProfileRecord

    organization = (await s.execute(select(Organization).where(Organization.role == "primary"))).scalar_one_or_none()
    if organization is None:
        organization = Organization(name=name, role="primary")
        s.add(organization)
        await s.flush()
        s.add(OrganizationProfileRecord(organization_id=organization.id, profile={"name": name}, source="api"))
        return
    record = (
        await s.execute(
            select(OrganizationProfileRecord).where(OrganizationProfileRecord.organization_id == organization.id)
        )
    ).scalar_one()
    record.profile = {**record.profile, "name": name}
    record.revision += 1


@pytest.mark.integration
async def test_a_renamed_organization_executes_the_next_run(monkeypatch):
    """The organization block opens the prompt: a new name is a new prompt."""
    async with _evaluated_agent(monkeypatch) as evaluation:
        await evaluation.change(lambda s, _ids: _organization(s, "Acme Bank"))
        _first, first_run = await evaluation.run()
        unchanged, _unchanged_run = await evaluation.run()
        await evaluation.change(lambda s, _ids: _organization(s, "Globex Hospital"))
        renamed, renamed_run = await evaluation.run()

    assert first_run.run_state["organization_context"]["summary_digest"] is not None
    assert unchanged.is_reused
    assert not renamed.is_reused
    assert (
        renamed_run.run_state["organization_context"]["summary_digest"]
        != first_run.run_state["organization_context"]["summary_digest"]
    )


@pytest.mark.integration
async def test_a_change_of_the_fleets_autonomy_executes_the_next_run(monkeypatch):
    """A fleet member's prompt states its fleet's autonomy level."""
    from app.models.fleet import Fleet, FleetMember
    from app.services.workspaces import create_workspace

    async def _join_fleet(s, ids) -> None:
        workspace = await create_workspace(s, user_id=ids.owner, name="Offices")
        fleet = Fleet(user_id=ids.owner, slug="office", name="Office", workspace_id=workspace.id)
        s.add(fleet)
        await s.flush()
        s.add(FleetMember(fleet_id=fleet.id, agent_id=ids.agent, role="member"))

    async def _lower_autonomy(s, _ids) -> None:
        (await s.execute(select(Fleet))).scalar_one().autonomy_level = "autonomous"

    async with _evaluated_agent(monkeypatch) as evaluation:
        await evaluation.change(_join_fleet)
        _first, first_run = await evaluation.run()
        await evaluation.change(_lower_autonomy)
        second, second_run = await evaluation.run()

    assert first_run.run_state["fleet_digest"] is not None
    assert not second.is_reused
    assert second_run.run_state["fleet_digest"] != first_run.run_state["fleet_digest"]


@pytest.mark.integration
async def test_reordering_prompts_sent_live_changes_nothing(monkeypatch):
    """Prompts with no version are sent oldest first, whatever the agent's order."""
    async with _evaluated_agent(monkeypatch) as evaluation:
        await evaluation.run()
        await evaluation.change(
            lambda s, ids: _set_agent(s, ids, prompt_ids=[str(ids.prompts[1]), str(ids.prompts[0])])
        )
        second, second_run = await evaluation.run()

    assert second.is_reused
    assert [p["name"] for p in second_run.run_state["prompts"]] == ["First", "Second"]


@pytest.mark.integration
async def test_reordering_pinned_prompts_executes_the_next_run(monkeypatch):
    """Pinned prompts are sent in pin order, which follows the agent's."""
    async with _evaluated_agent(monkeypatch, versioned_prompts=True) as evaluation:
        _first, first_run = await evaluation.run()
        await evaluation.change(
            lambda s, ids: _set_agent(s, ids, prompt_ids=[str(ids.prompts[1]), str(ids.prompts[0])])
        )
        second, second_run = await evaluation.run()

    assert not second.is_reused
    assert [p["name"] for p in second_run.run_state["prompts"]] == ["Second", "First"]
    assert second_run.run_state["prompt_fragment_digest"] != first_run.run_state["prompt_fragment_digest"]


@pytest.mark.integration
async def test_reordering_knowledge_bases_executes_the_next_run(monkeypatch):
    """The prompt lists the knowledge bases in the agent's order."""
    async with _evaluated_agent(monkeypatch) as evaluation:
        _first, first_run = await evaluation.run()
        await evaluation.change(lambda s, ids: _set_agent(s, ids, knowledge_base_ids=[str(ids.second_kb), str(ids.kb)]))
        second, second_run = await evaluation.run()

    assert not second.is_reused
    assert [kb["name"] for kb in first_run.run_state["knowledge_bases"]] == ["Policies", "Runbooks"]
    assert [kb["name"] for kb in second_run.run_state["knowledge_bases"]] == ["Runbooks", "Policies"]


@pytest.mark.integration
async def test_dismissing_a_built_in_tools_notice_changes_nothing(monkeypatch):
    """The notice dismissals the agent page stores in ``config`` are read by no turn."""
    from app.services.builtin_tool_release_notice import DISMISSED_CONFIG_KEY

    async with _evaluated_agent(monkeypatch) as evaluation:
        await evaluation.run()
        await evaluation.change(lambda s, ids: _set_agent(s, ids, config={DISMISSED_CONFIG_KEY: ["web.search"]}))
        second, second_run = await evaluation.run()

    assert second.is_reused
    assert second_run.run_state["config"] == {}


@pytest.mark.integration
async def test_organization_notes_count_when_the_turn_sends_them(monkeypatch):
    """With no pinned persona, the notes follow the agent's own persona."""
    async with _evaluated_agent(monkeypatch, agent_fields={"persona": "Follow your skill."}) as evaluation:
        _first, first_run = await evaluation.run()
        await evaluation.change(lambda s, ids: _set_agent(s, ids, customer_notes="Answer in French."))
        second, second_run = await evaluation.run()

    assert first_run.persona_version_number is None
    assert not second.is_reused
    assert "customer_notes_digest" not in first_run.run_state
    assert "customer_notes_digest" in second_run.run_state


@pytest.mark.integration
async def test_organization_notes_change_nothing_under_a_pinned_persona(monkeypatch):
    """A run that pins its persona sends the pinned text alone, without the notes."""
    async with _evaluated_agent(monkeypatch) as evaluation:
        await evaluation.run()
        await evaluation.change(lambda s, ids: _set_agent(s, ids, customer_notes="Answer in French."))
        second, second_run = await evaluation.run()

    assert second.is_reused
    assert "customer_notes_digest" not in second_run.run_state


@pytest.mark.integration
async def test_a_resumed_run_keeps_the_record_of_its_first_start(monkeypatch):
    """The record is the state of the run's first start; the entries still fingerprint the current one."""
    first_start = {"recorded": "at the first start"}
    async with _evaluated_agent(monkeypatch) as evaluation:
        fresh, _fresh_run = await evaluation.run()
        async with evaluation.sessions() as s:
            [created] = await evaluations_api.trigger_evaluation(
                evaluation_id=str(evaluation.ids.evaluation),
                body=TriggerEvaluationRequest(reuse="off"),
                user=await s.get(User, evaluation.ids.owner),
                db=s,
            )
            (await s.get(EvaluationRun, uuid.UUID(str(created["id"])))).run_state = first_start
            await s.commit()
        async with evaluation.sessions() as s:
            await ee.execute_evaluation_run(s, str(created["id"]))
        async with evaluation.sessions() as s:
            resumed = await s.get(EvaluationRun, uuid.UUID(str(created["id"])))
            result = (
                await s.execute(select(EvaluationResult).where(EvaluationResult.run_id == resumed.id))
            ).scalar_one()

    assert resumed.run_state == first_start
    assert result.input_fingerprint == fresh.input_fingerprint


@pytest.mark.integration
async def test_a_resumed_run_with_no_record_and_settled_entries_records_none(monkeypatch):
    """Entries settled before the resume never ran with the state read now:
    a run started before the column, or whose first read failed, stays without a record."""
    from datetime import UTC, datetime

    async with _evaluated_agent(monkeypatch) as evaluation:
        async with evaluation.sessions() as s:
            [created] = await evaluations_api.trigger_evaluation(
                evaluation_id=str(evaluation.ids.evaluation),
                body=TriggerEvaluationRequest(reuse="off"),
                user=await s.get(User, evaluation.ids.owner),
                db=s,
            )
            run = await s.get(EvaluationRun, uuid.UUID(str(created["id"])))
            # Put back to pending after a stop: started, one entry settled.
            run.started_at = datetime.now(UTC)
            entry_id = (await s.execute(select(DatasetEntry.id))).scalar_one()
            s.add(EvaluationResult(run_id=run.id, entry_id=entry_id, agent_output="MARKER", score=80, sub_scores={}))
            await s.commit()
        async with evaluation.sessions() as s:
            await ee.execute_evaluation_run(s, str(created["id"]))
        async with evaluation.sessions() as s:
            resumed = await s.get(EvaluationRun, uuid.UUID(str(created["id"])))

    assert resumed.status == "completed"
    assert resumed.run_state is None
    assert evaluation.agent_calls == []


@pytest.mark.integration
async def test_a_placebo_skill_is_recorded_as_the_text_the_run_sends(monkeypatch):
    from app.services.builtin_tools import SkillSubstitute

    async with _evaluated_agent(monkeypatch) as evaluation:
        real = await evaluation.state({})
        placebo = await evaluation.state(
            {
                "skill_substitutes": {
                    str(evaluation.ids.skill): SkillSubstitute(name="neutral", description="", content="Be brief.")
                }
            }
        )

    assert real["skills"][0]["digest"] != placebo["skills"][0]["digest"]
