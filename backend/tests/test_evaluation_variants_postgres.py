"""An evaluation's variants through its routes, on real PostgreSQL (dev-docs/evaluation-variants.md).

``GET/POST/PATCH/DELETE /evaluations/{id}/variants``: a variant is checked
against the catalog and against its agent before any write (a target the agent
binds, a version that exists, a change that changes something), its name is
unique per agent and never the reference's label, and it follows its
evaluation: admin routes, removed with the agent's link, copied with the
evaluation. The catalog alone: ``tests/test_evaluation_variant_ops.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api import deps
from app.api.v1 import evaluations as evaluations_api
from app.core.database import get_db
from app.models.agent import Agent
from app.models.agent_skill import AgentSkill
from app.models.custom_tool import CustomTool
from app.models.evaluation import Evaluation, EvaluationAgent, EvaluationVariant
from app.models.knowledge_base import KnowledgeBase
from app.models.mcp_server import MCPServer
from app.models.prompt import Prompt
from app.models.prompt_version import PromptVersion
from app.models.skill_version import SkillVersion
from app.models.user import User
from app.services.evaluation.variants import store as variant_store
from tests.scratch_database import ALL_TABLES, LOCK_WAITERS_IN_THIS_DATABASE, scratch_database

pytestmark = pytest.mark.integration

PERSONA = "You triage SOC alerts by the company's policy."
# A Prompt the agent does not attach: fixed, so every xdist worker collects the same test ids.
UNKNOWN_PROMPT = "3d8f2b61-9a4e-4c7b-b105-6e2f9c8a1d03"


def _scratch(name: str):
    return scratch_database(name, tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True)


@asynccontextmanager
async def _client(sessions, user: User) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.include_router(evaluations_api.router, prefix="/api/v1/evaluations")

    async def _get_db():
        async with sessions() as session:
            yield session

    async def _allowed() -> None:
        return None

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[deps.get_current_user] = lambda: user
    app.dependency_overrides[deps.require_ai_enabled] = _allowed
    app.dependency_overrides[deps.require_agentic_ai] = _allowed
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _seed(sessions, *, execution_mode: str = "full_loop", **agent_fields) -> SimpleNamespace:
    """An admin, an evaluation linking an agent with a versioned persona, a Prompt and a skill."""
    async with sessions() as db:
        admin = User(email=f"a-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x", full_name="A", role="admin")
        member = User(email=f"m-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x", full_name="M", role="user")
        db.add_all([admin, member])
        await db.flush()
        prompt = Prompt(user_id=admin.id, name="Style guide", content="Write short paragraphs.")
        skill = AgentSkill(user_id=admin.id, name="Triage", content="Sort by severity first.")
        unbound = AgentSkill(user_id=admin.id, name="Unbound", content="Never used.")
        db.add_all([prompt, skill, unbound])
        await db.flush()
        agent = Agent(
            name="Analyst",
            slug=f"analyst-{uuid.uuid4().hex[:8]}",
            user_id=admin.id,
            persona=PERSONA,
            prompt_ids=[str(prompt.id)],
            skill_ids=[str(skill.id)],
            **agent_fields,
        )
        evaluation = Evaluation(user_id=admin.id, name="E", family="PROSE", execution_mode=execution_mode)
        db.add_all([agent, evaluation])
        await db.flush()
        db.add_all(
            [
                EvaluationAgent(evaluation_id=evaluation.id, agent_id=agent.id),
                PromptVersion(agent_id=agent.id, version_number=1, content="You answer alerts."),
                PromptVersion(agent_id=agent.id, version_number=2, content=PERSONA),
                PromptVersion(prompt_id=prompt.id, version_number=1, content="Write long paragraphs."),
                PromptVersion(prompt_id=prompt.id, version_number=2, content="Write short paragraphs."),
                SkillVersion(skill_id=skill.id, version_number=1, content="Sort by date."),
                SkillVersion(skill_id=skill.id, version_number=2, content="Sort by severity first."),
            ]
        )
        await db.commit()
        return SimpleNamespace(
            admin=admin,
            member=member,
            agent_id=str(agent.id),
            evaluation_id=str(evaluation.id),
            prompt=f"prompt:{prompt.id}",
            skill=f"skill:{skill.id}",
            unbound=f"skill:{unbound.id}",
        )


def _body(seed, name: str = "Cooler", changes: list[dict] | None = None, **extra) -> dict:
    return {
        "agent_id": seed.agent_id,
        "name": name,
        "changes": changes or [{"op": "set", "target": "temperature", "value": 0.2}],
        **extra,
    }


def _url(seed, variant_id: str | None = None) -> str:
    base = f"/api/v1/evaluations/{seed.evaluation_id}/variants"
    return f"{base}/{variant_id}" if variant_id else base


async def test_a_variant_is_created_listed_and_names_its_targets():
    async with _scratch("variants_create") as scratch:
        seed = await _seed(scratch.sessions)
        changes = [
            {"op": "set", "target": "temperature", "value": 0.2},
            {"op": "pin", "target": seed.prompt, "value": 1},
            {"op": "remove", "target": seed.skill},
        ]
        async with _client(scratch.sessions, seed.admin) as client:
            created = await client.post(_url(seed), json=_body(seed, "  Cooler, older style  ", changes))
            second = await client.post(
                _url(seed), json=_body(seed, "No persona", [{"op": "remove", "target": "persona"}])
            )
            listed = await client.get(_url(seed))

        assert created.status_code == 201, created.text
        variant = created.json()
        assert variant["name"] == "Cooler, older style"
        assert variant["revision"] == 1
        assert variant["enabled"] is True
        assert variant["changes"] == [
            {"op": "set", "target": "temperature", "value": 0.2, "target_name": None},
            {"op": "pin", "target": seed.prompt, "value": 1, "target_name": "Style guide"},
            {"op": "remove", "target": seed.skill, "value": None, "target_name": "Triage"},
        ]
        assert second.status_code == 201, second.text
        assert [row["name"] for row in listed.json()] == ["Cooler, older style", "No persona"]
        assert [row["position"] for row in listed.json()] == [0, 1]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ([{"op": "set", "target": "temperature", "value": 0.7}], "already runs at temperature 0.7"),
        ([{"op": "set", "target": "persona", "value": f"  {PERSONA} "}], "is the agent's persona"),
        ([{"op": "pin", "target": "persona", "value": 2}], "is the persona the agent runs"),
        ([{"op": "pin", "target": "persona", "value": 9}], "has no version 9"),
        ([{"op": "pin", "target": "{prompt}", "value": 2}], "the one the agent runs for Prompt 'Style guide'"),
        ([{"op": "pin", "target": "{skill}", "value": 7}], "has no version 7"),
        ([{"op": "set", "target": "{skill}", "value": "Sort by severity first."}], "content of skill 'Triage'"),
        ([{"op": "remove", "target": "{unbound}"}], "is not bound to the agent"),
        ([{"op": "remove", "target": f"prompt:{UNKNOWN_PROMPT}"}], "is not attached to the agent"),
        # 10 and 12 both run at the chat floor of 15.
        ([{"op": "set", "target": "max_iterations", "value": 12}], "already runs with 15 iterations"),
        ([{"op": "set", "target": "temperature", "value": 9}], "between 0 and 2"),
    ],
)
async def test_a_change_the_agent_refuses_answers_422_and_writes_nothing(changes, message):
    async with _scratch("variants_refused") as scratch:
        seed = await _seed(scratch.sessions, temperature=0.7, max_iterations=10)
        for change in changes:
            change["target"] = change["target"].format(prompt=seed.prompt, skill=seed.skill, unbound=seed.unbound)
        async with _client(scratch.sessions, seed.admin) as client:
            response = await client.post(_url(seed), json=_body(seed, changes=changes))
            listed = await client.get(_url(seed))

        assert response.status_code == 422, response.text
        assert message in response.json()["detail"]
        assert listed.json() == []


async def _bind_elements(sessions, seed) -> SimpleNamespace:
    """The seeded agent with one element of each removable kind, a pipeline step and a group with sub-suites."""
    async with sessions() as db:
        tool = CustomTool(user_id=seed.admin.id, name="Enricher")
        step = CustomTool(user_id=seed.admin.id, name="Normaliser")
        server = MCPServer(user_id=seed.admin.id, name="Intel feed")
        base = KnowledgeBase(user_id=seed.admin.id, name="Playbooks")
        peer = Agent(name="Reviewer", slug=f"reviewer-{uuid.uuid4().hex[:8]}", user_id=seed.admin.id)
        db.add_all([tool, step, server, base, peer])
        await db.flush()
        deleted = str(uuid.uuid4())
        agent = await db.get(Agent, uuid.UUID(seed.agent_id))
        agent.builtin_tool_ids = ["web", "generate_presentation", "coordination"]
        agent.custom_tool_ids = [str(tool.id), str(step.id), deleted]
        agent.mcp_server_ids = [str(server.id)]
        agent.knowledge_base_ids = [str(base.id)]
        agent.handover_agent_ids = [str(peer.id)]
        agent.integration_bindings = {"opencti": str(uuid.uuid4())}
        agent.integration_template_bindings = ["slack"]
        agent.prepare_tool_ref = {"source": "custom_tool", "tool_id": str(step.id), "tool_name": "normalise"}
        agent.finalize_tool_ref = {"source": "integration", "provider": "slack", "tool_name": "post"}
        await db.commit()
        return SimpleNamespace(
            tool=f"custom_tool:{tool.id}",
            step=f"custom_tool:{step.id}",
            deleted=f"custom_tool:{deleted}",
            server=f"mcp_server:{server.id}",
            base=f"knowledge_base:{base.id}",
            peer=f"handover:{peer.id}",
        )


async def test_a_variant_removes_an_element_of_each_kind_and_names_the_rows():
    async with _scratch("variants_removals") as scratch:
        seed = await _seed(scratch.sessions)
        bound = await _bind_elements(scratch.sessions, seed)
        targets = ["builtin_tool:web", bound.tool, bound.server, bound.base, "integration:opencti", bound.peer]
        changes = [{"op": "remove", "target": target} for target in targets]
        async with _client(scratch.sessions, seed.admin) as client:
            response = await client.post(_url(seed), json=_body(seed, "Bare", changes))

        assert response.status_code == 201, response.text
        assert [(c["target"], c["target_name"]) for c in response.json()["changes"]] == [
            ("builtin_tool:web", None),
            (bound.tool, "Enricher"),
            (bound.server, "Intel feed"),
            (bound.base, "Playbooks"),
            ("integration:opencti", None),
            (bound.peer, "Reviewer"),
        ]


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("builtin_tool:code_interpreter", "does not bind built-in tool group 'code_interpreter'"),
        ("integration:jira", "does not bind integration 'jira'"),
        (f"handover:{UNKNOWN_PROMPT}", "does not bind handover agent"),
        ("{deleted}", "Custom tool {id} no longer exists"),
        ("{step}", "pipeline runs custom tool"),
        ("integration:slack", "pipeline runs integration 'slack'"),
        # Sub-suites the turn wires from ``coordination`` and ``generate_presentation``: never bound.
        ("builtin_tool:shared_state", "does not bind built-in tool group 'shared_state'"),
        ("builtin_tool:template_search", "does not bind built-in tool group 'template_search'"),
    ],
)
async def test_a_removal_no_run_would_measure_is_refused(target, message):
    async with _scratch("variants_removal_refused") as scratch:
        seed = await _seed(scratch.sessions)
        bound = await _bind_elements(scratch.sessions, seed)
        target = target.format(deleted=bound.deleted, step=bound.step)
        async with _client(scratch.sessions, seed.admin) as client:
            response = await client.post(_url(seed), json=_body(seed, changes=[{"op": "remove", "target": target}]))

        assert response.status_code == 422, response.text
        assert message.format(id=target.partition(":")[2]) in response.json()["detail"]


async def test_a_cap_above_the_chat_floor_is_a_change():
    async with _scratch("variants_cap") as scratch:
        seed = await _seed(scratch.sessions, max_iterations=10)
        async with _client(scratch.sessions, seed.admin) as client:
            response = await client.post(
                _url(seed), json=_body(seed, changes=[{"op": "set", "target": "max_iterations", "value": 40}])
            )
        assert response.status_code == 201, response.text


@pytest.mark.parametrize(
    ("agent_fields", "execution_mode", "changes", "message"),
    [
        ({"skip_llm": True}, "full_loop", None, "pipeline without the model"),
        ({}, "llm_only", [{"op": "set", "target": "guardrails", "value": "Never guess."}], "LLM Only"),
    ],
)
async def test_a_variant_no_run_would_apply_is_refused(agent_fields, execution_mode, changes, message):
    async with _scratch("variants_unapplied") as scratch:
        seed = await _seed(scratch.sessions, execution_mode=execution_mode, **agent_fields)
        async with _client(scratch.sessions, seed.admin) as client:
            response = await client.post(_url(seed), json=_body(seed, changes=changes))
        assert response.status_code == 422
        assert message in response.json()["detail"]


async def test_switching_to_llm_only_is_refused_while_a_variant_would_not_apply():
    async with _scratch("variants_mode_switch") as scratch:
        seed = await _seed(scratch.sessions)
        evaluation_url = f"/api/v1/evaluations/{seed.evaluation_id}"
        async with _client(scratch.sessions, seed.admin) as client:
            guardrails = [{"op": "set", "target": "guardrails", "value": "Never guess."}]
            created = await client.post(_url(seed), json=_body(seed, "Stricter", guardrails, enabled=False))
            refused = await client.put(evaluation_url, json={"execution_mode": "llm_only"})
            await client.delete(_url(seed, created.json()["id"]))
            await client.post(_url(seed), json=_body(seed, "Cooler"))
            accepted = await client.put(evaluation_url, json={"execution_mode": "llm_only"})

        assert refused.status_code == 422, refused.text
        assert "'Stricter' cannot run on an LLM Only evaluation" in refused.json()["detail"]
        assert accepted.status_code == 200, accepted.text
        async with scratch.sessions() as db:
            assert (await db.get(Evaluation, uuid.UUID(seed.evaluation_id))).execution_mode == "llm_only"


async def test_two_variants_of_one_name_at_once_store_one_and_refuse_the_other():
    async with _scratch("variants_race") as scratch:
        seed = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seed.admin) as client:
            responses = await asyncio.gather(
                client.post(_url(seed), json=_body(seed, "Cooler")),
                client.post(_url(seed), json=_body(seed, "cooler")),
            )

        assert sorted(response.status_code for response in responses) == [201, 422]
        async with scratch.sessions() as db:
            assert len((await db.execute(select(EvaluationVariant))).scalars().all()) == 1


async def test_names_are_unique_per_agent_and_never_the_reference_label():
    async with _scratch("variants_names") as scratch:
        seed = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seed.admin) as client:
            assert (await client.post(_url(seed), json=_body(seed, "Cooler"))).status_code == 201
            duplicate = await client.post(_url(seed), json=_body(seed, "cooler"))
            reference = await client.post(_url(seed), json=_body(seed, "As configured"))
            stranger = await client.post(_url(seed), json={**_body(seed, "Other"), "agent_id": str(uuid.uuid4())})

        assert duplicate.status_code == 422
        assert "already has a variant named 'cooler'" in duplicate.json()["detail"]
        assert reference.status_code == 422
        assert stranger.status_code == 422
        assert "not one of the evaluation's agents" in stranger.json()["detail"]


async def test_an_edit_of_the_name_or_the_changes_bumps_the_revision_a_switch_does_not():
    async with _scratch("variants_update") as scratch:
        seed = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seed.admin) as client:
            variant_id = (await client.post(_url(seed), json=_body(seed))).json()["id"]
            switched = await client.patch(_url(seed, variant_id), json={"enabled": False})
            renamed = await client.patch(_url(seed, variant_id), json={"name": "Coolest"})
            same = await client.patch(_url(seed, variant_id), json={"name": "Coolest"})
            refused = await client.patch(
                _url(seed, variant_id), json={"changes": [{"op": "set", "target": "temperature", "value": 5}]}
            )
            changed = await client.patch(
                _url(seed, variant_id), json={"changes": [{"op": "set", "target": "reasoning_effort", "value": "low"}]}
            )
            missing = await client.patch(_url(seed, str(uuid.uuid4())), json={"enabled": True})

        assert (switched.json()["enabled"], switched.json()["revision"]) == (False, 1)
        assert (renamed.json()["name"], renamed.json()["revision"]) == ("Coolest", 2)
        assert same.json()["revision"] == 2
        assert refused.status_code == 422
        assert changed.json()["revision"] == 3
        assert changed.json()["changes"][0]["target"] == "reasoning_effort"
        assert missing.status_code == 404


async def test_a_rename_and_a_change_at_once_both_land_and_bump_the_revision_twice():
    async with _scratch("variants_update_race") as scratch:
        seed = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seed.admin) as client:
            variant_id = (await client.post(_url(seed), json=_body(seed))).json()["id"]
            # Both edits are sent while another transaction holds the evaluation's
            # lock, and it is released once both wait on it: each must read the
            # variant after the other one's write, not before.
            async with scratch.sessions() as holder, scratch.sessions() as observer:
                await variant_store.lock_evaluation(holder, uuid.UUID(seed.evaluation_id))
                edits = [
                    asyncio.create_task(client.patch(_url(seed, variant_id), json={"name": "Coolest"})),
                    asyncio.create_task(
                        client.patch(
                            _url(seed, variant_id),
                            json={"changes": [{"op": "set", "target": "reasoning_effort", "value": "low"}]},
                        )
                    ),
                ]
                for _ in range(150):
                    waiting = (await observer.execute(LOCK_WAITERS_IN_THIS_DATABASE)).scalar_one()
                    await observer.rollback()
                    if waiting == 2:
                        break
                    await asyncio.sleep(0.02)
                assert waiting == 2, "both edits wait for the evaluation's lock"
                await holder.commit()
            responses = await asyncio.gather(*edits)

        assert [response.status_code for response in responses] == [200, 200]
        async with scratch.sessions() as db:
            variant = await db.get(EvaluationVariant, uuid.UUID(variant_id))
            assert (variant.name, variant.changes[0]["target"], variant.revision) == ("Coolest", "reasoning_effort", 3)


async def test_a_variant_is_deleted_and_removing_the_agent_deletes_its_variants():
    async with _scratch("variants_delete") as scratch:
        seed = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seed.admin) as client:
            first = (await client.post(_url(seed), json=_body(seed, "One"))).json()["id"]
            await client.post(_url(seed), json=_body(seed, "Two", [{"op": "remove", "target": "persona"}]))
            deleted = await client.delete(_url(seed, first))
            remaining = await client.get(_url(seed))
            unlinked = await client.delete(f"/api/v1/evaluations/{seed.evaluation_id}/agents/{seed.agent_id}")
            relinked = await client.post(
                f"/api/v1/evaluations/{seed.evaluation_id}/agents", json={"agent_ids": [seed.agent_id]}
            )
            after = await client.get(_url(seed))

        assert deleted.status_code == 204
        assert [row["name"] for row in remaining.json()] == ["Two"]
        assert unlinked.status_code == 204
        assert relinked.status_code == 200
        assert after.json() == []


async def test_a_copy_of_the_evaluation_takes_its_variants():
    async with _scratch("variants_copy") as scratch:
        seed = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seed.admin) as client:
            await client.post(_url(seed), json=_body(seed, "Cooler", enabled=False))
            copy = await client.post(f"/api/v1/evaluations/{seed.evaluation_id}/copy")
            copied = await client.get(f"/api/v1/evaluations/{copy.json()['id']}/variants")

        assert copy.status_code == 201, copy.text
        [variant] = copied.json()
        assert (variant["name"], variant["enabled"], variant["agent_id"]) == ("Cooler", False, seed.agent_id)
        assert variant["evaluation_id"] == copy.json()["id"]
        async with scratch.sessions() as db:
            assert len((await db.execute(select(EvaluationVariant))).scalars().all()) == 2


async def test_deleting_the_agent_deletes_its_variants():
    async with _scratch("variants_agent_gone") as scratch:
        seed = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seed.admin) as client:
            await client.post(_url(seed), json=_body(seed))
        async with scratch.sessions() as db:
            await db.delete(await db.get(Agent, uuid.UUID(seed.agent_id)))
            await db.commit()
            assert (await db.execute(select(EvaluationVariant))).scalars().all() == []


async def test_a_member_reaches_no_variant_route():
    async with _scratch("variants_member") as scratch:
        seed = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seed.member) as client:
            responses = [
                await client.get(_url(seed)),
                await client.post(_url(seed), json=_body(seed)),
                await client.patch(_url(seed, str(uuid.uuid4())), json={"enabled": False}),
                await client.delete(_url(seed, str(uuid.uuid4()))),
            ]
        assert [response.status_code for response in responses] == [403] * 4
