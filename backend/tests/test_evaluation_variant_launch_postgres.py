"""A launch with variants and repeated trials, on real PostgreSQL (dev-docs/evaluation-variants.md, 6.2, D7 to D12).

The trigger runs each agent x model cell as configured and with each selected
variant, every cell once per trial, interleaved and owned by one execution;
each variant run stores the variant as it was. What refuses a launch writes
nothing, and the estimate counts what the trigger would run. At run time the
variant's changes overlay the run's version snapshot, from the stored snapshot
and never from the variant's row; no run of the launch reuses an answer, and a
variant's answer is fingerprinted apart from the agent's.
"""

from __future__ import annotations

import uuid
from collections import Counter
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from app.models.agent import Agent
from app.models.evaluation import EvaluationResult, EvaluationRun, EvaluationVariant
from app.models.prompt_version import PromptVersion
from app.models.skill_version import SkillVersion
from app.services import evaluation_engine as ee
from app.services.builtin_tools.evaluations import build_evaluation_tools
from app.services.evaluation import params as run_params
from app.services.evaluation.placebo_arms import MAX_COMPARISON_EXECUTIONS
from app.services.evaluation.resume_secret import stored_trigger_config
from app.services.evaluation.training import trajectories
from app.services.evaluation.variants import launch as variant_launch
from app.tools.base import ToolCall
from tests.test_evaluation_placebo_runs_postgres import (
    PERSONA,
    _client,
    _count,
    _no_wake,  # noqa: F401 - autouse fixture
    _runs,
    _scratch,
    _stub_runs,
)
from tests.test_evaluation_placebo_runs_postgres import _seed as _seed_evaluation

pytestmark = pytest.mark.integration

COOLER = [{"op": "set", "target": "temperature", "value": 0.2}]


async def _seed(sessions, **fields) -> SimpleNamespace:
    """The placebo suite's evaluation (one agent with a Prompt and a skill, two entries), with versions to pin."""
    seeded = await _seed_evaluation(sessions, config=fields.pop("placebo_config", None), **fields)
    async with sessions() as db:
        db.add_all(
            [
                PromptVersion(agent_id=seeded.agent_id, version_number=1, content="You answer alerts."),
                PromptVersion(agent_id=seeded.agent_id, version_number=2, content=PERSONA),
                PromptVersion(prompt_id=seeded.prompt_id, version_number=1, content="Write long paragraphs."),
                PromptVersion(prompt_id=seeded.prompt_id, version_number=2, content="Write short paragraphs."),
                SkillVersion(skill_id=seeded.skill_id, version_number=1, content="Sort by date."),
                SkillVersion(skill_id=seeded.skill_id, version_number=2, content="Sort by severity first."),
            ]
        )
        await db.commit()
    return seeded


def _url(seeded, path: str = "") -> str:
    return f"/api/v1/evaluations/{seeded.evaluation_id}{path}"


async def _variant(client, seeded, name: str, changes: list[dict], **fields) -> str:
    response = await client.post(
        _url(seeded, "/variants"), json={"agent_id": str(seeded.agent_id), "name": name, "changes": changes, **fields}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_a_trigger_runs_each_enabled_variant_beside_the_agent_five_times_interleaved():
    async with _scratch("variant_launch_trigger") as scratch:
        seeded = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seeded.admin) as client:
            cooler = await _variant(client, seeded, "Cooler", COOLER)
            await _variant(client, seeded, "Off", [{"op": "remove", "target": "persona"}], enabled=False)
            response = await client.post(_url(seeded, "/trigger"), json={})

        runs = await _runs(scratch.sessions, seeded.evaluation_id)
        async with scratch.sessions() as db:
            reuse = {
                p["value"] for run in runs for p in await run_params.get_run_params(db, run.id) if p["key"] == "reuse"
            }

    assert response.status_code == 200, response.text
    # (the agent as configured + one enabled variant) x 5 trials.
    assert len(response.json()) == len(runs) == 10
    assert [run.trial_index for run in runs] == [0, 0, 1, 1, 2, 2, 3, 3, 4, 4]
    assert Counter(str(run.variant_id) for run in runs) == {"None": 5, cooler: 5}
    assert len({run.launch_id for run in runs}) == len({run.owner_execution_id for run in runs}) == 1
    assert reuse == {"off"}
    variant_run = next(run for run in runs if run.variant_id is not None)
    assert variant_run.variant_snapshot == {"name": "Cooler", "revision": 1, "changes": COOLER}
    # The variant runs on the version snapshot the reference runs on (D9).
    reference = next(run for run in runs if run.variant_id is None)
    assert (variant_run.persona_version_number, variant_run.prompt_versions, variant_run.skill_versions) == (
        reference.persona_version_number,
        reference.prompt_versions,
        reference.skill_versions,
    )
    served = {run["variant_id"]: run["variant_snapshot"] for run in response.json()}
    assert served == {None: None, cooler: variant_run.variant_snapshot}


async def test_a_trigger_names_its_variants_and_its_trials():
    async with _scratch("variant_launch_selection") as scratch:
        seeded = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seeded.admin) as client:
            cooler = await _variant(client, seeded, "Cooler", COOLER)
            await _variant(client, seeded, "Low effort", [{"op": "set", "target": "reasoning_effort", "value": "low"}])
            named = await client.post(_url(seeded, "/trigger"), json={"variants": [cooler], "trials": 2})
            trials_only = await client.post(_url(seeded, "/trigger"), json={"variants": [], "trials": 3})
            ordinary = await client.post(_url(seeded, "/trigger"), json={"variants": []})
        async with scratch.sessions() as db:
            params = await run_params.get_run_params(db, uuid.UUID(ordinary.json()[0]["id"]))

    cells = [(run["variant_id"], run["trial_index"]) for run in named.json()]
    # Each trial holds both cells, in an order of its own (D9); trial 0 runs before trial 1.
    assert Counter(cells) == {(None, 0): 1, (cooler, 0): 1, (None, 1): 1, (cooler, 1): 1}
    assert [trial for _, trial in cells] == [0, 0, 1, 1]
    assert [(run["variant_id"], run["trial_index"]) for run in trials_only.json()] == [(None, 0), (None, 1), (None, 2)]
    # No variant and one trial: an ordinary launch, whose runs may reuse.
    assert [(run["variant_id"], run["trial_index"]) for run in ordinary.json()] == [(None, 0)]
    assert "off" not in {p["value"] for p in params if p["key"] == "reuse"}


@pytest.mark.parametrize(
    ("body", "fields", "detail"),
    [
        ({"variants": [str(uuid.uuid4())]}, {}, "Not a variant of this evaluation"),
        ({"trials": 2}, {"callback": True}, "cannot wait for external callbacks"),
        (
            {"placebo": True, "trials": 2},
            {"placebo_config": {"targets": [{"kind": "persona"}], "trials_per_entry": 2}},
            "A placebo comparison runs its own arms and trials",
        ),
        ({"trials": 0}, {}, "greater than or equal to 1"),
        ({"trials": 31}, {}, "less than or equal to 30"),
        ({"trials": 2, "reuse": "on"}, {}, "never reuses answers"),
        (
            {"placebo": True, "reuse": "on"},
            {"placebo_config": {"targets": [{"kind": "persona"}], "trials_per_entry": 2}},
            "never reuses answers",
        ),
    ],
    ids=["unknown-variant", "callback-mode", "placebo", "no-trial", "too-many-trials", "reuse-on", "placebo-reuse-on"],
)
async def test_a_refused_launch_writes_nothing(body, fields, detail):
    fields = dict(fields)
    async with _scratch("variant_launch_refused") as scratch:
        if fields.pop("callback", False):
            fields["trigger_config"] = stored_trigger_config(
                {"await_callback": True, "resume_secret": "a-resume-secret"}
            )
        seeded = await _seed(scratch.sessions, **fields)
        async with _client(scratch.sessions, seeded.admin) as client:
            response = await client.post(_url(seeded, "/trigger"), json=body)

        assert response.status_code == 422, response.text
        assert detail in str(response.json()["detail"])
        assert await _count(scratch.sessions, EvaluationRun) == 0


async def test_a_variant_its_agent_no_longer_accepts_refuses_the_launch():
    async with _scratch("variant_launch_stale") as scratch:
        seeded = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seeded.admin) as client:
            await _variant(client, seeded, "Cooler", COOLER)
            async with scratch.sessions() as db:
                await db.execute(update(Agent).where(Agent.id == seeded.agent_id).values(temperature=0.2))
                await db.commit()
            response = await client.post(_url(seeded, "/trigger"), json={})

        assert response.status_code == 422
        assert response.json()["detail"] == (
            "Variant 'Cooler' of agent 'Analyst' no longer applies: The agent already runs at temperature 0.2"
        )
        assert await _count(scratch.sessions, EvaluationRun) == 0


async def test_a_launch_over_the_execution_cap_is_refused(monkeypatch):
    monkeypatch.setattr(variant_launch, "MAX_COMPARISON_EXECUTIONS", 10)
    async with _scratch("variant_launch_cap") as scratch:
        seeded = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seeded.admin) as client:
            await _variant(client, seeded, "Cooler", COOLER)
            response = await client.post(_url(seeded, "/trigger"), json={})

        assert response.status_code == 422
        assert response.json()["detail"] == (
            "This launch would run 20 agent executions (10 runs x 2 entries); the limit is 10"
        )
        assert await _count(scratch.sessions, EvaluationRun) == 0


async def test_unapproved_tools_need_a_confirmation():
    async with _scratch("variant_launch_tools") as scratch:
        seeded = await _seed(scratch.sessions, agent_fields={"mcp_server_ids": [str(uuid.uuid4())]})
        async with _client(scratch.sessions, seeded.admin) as client:
            await _variant(client, seeded, "Cooler", COOLER)
            refused = await client.post(_url(seeded, "/trigger"), json={})
            confirmed = await client.post(_url(seeded, "/trigger"), json={"confirm_write_tools": True})

    assert refused.status_code == 422
    assert refused.json()["detail"] == (
        "This launch repeats, for every variant and trial, the calls of tools this evaluation runs "
        "without approval (Analyst: 1 MCP server(s)). Send confirm_write_tools to launch it."
    )
    assert confirmed.status_code == 200
    assert len(confirmed.json()) == 10


async def test_the_estimate_counts_what_the_trigger_runs():
    async with _scratch("variant_launch_estimate") as scratch:
        seeded = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seeded.admin) as client:
            ordinary = await client.post(_url(seeded, "/estimate"), json={})
            cooler = await _variant(client, seeded, "Cooler", COOLER)
            # gpt-4o takes no reasoning effort: the variant gets no run on it (D3).
            effort = await _variant(
                client, seeded, "Low effort", [{"op": "set", "target": "reasoning_effort", "value": "low"}]
            )
            estimate = await client.post(_url(seeded, "/estimate"), json={"trials": 3})
            written = await _count(scratch.sessions, EvaluationRun)
            launched = await client.post(_url(seeded, "/trigger"), json={"trials": 1})
            unknown = str(uuid.uuid4())
            refused = await client.post(_url(seeded, "/estimate"), json={"variants": [unknown]})

    assert written == 0
    assert ordinary.status_code == 200, ordinary.text
    assert {k: ordinary.json()[k] for k in ("runs", "trials", "variants", "agent_executions", "refusals")} == {
        "runs": 1,
        "trials": 1,
        "variants": [],
        "agent_executions": 2,
        "refusals": [],
    }
    body = estimate.json()
    assert (body["runs"], body["trials"], body["agent_executions"], body["judge_calls"]) == (6, 3, 12, 12)
    assert body["variants"] == [{"id": cooler, "name": "Cooler", "agent_id": str(seeded.agent_id)}]
    assert body["estimated_tokens"] is None
    assert body["execution_cap"] == MAX_COMPARISON_EXECUTIONS
    assert body["skipped"] == [
        {"variant_id": effort, "model_id": "gpt-4o", "reason": "The model takes no reasoning effort"}
    ]
    # The trigger runs what the estimate counts, and nothing before it.
    assert Counter(run["variant_id"] for run in launched.json()) == {None: 1, cooler: 1}
    assert refused.status_code == 200, refused.text
    assert refused.json()["refusals"] == [f"Not a variant of this evaluation: {unknown}"]


async def test_each_run_applies_its_variant_from_its_snapshot_and_none_reuses(monkeypatch):
    calls = _stub_runs(monkeypatch)
    async with _scratch("variant_launch_run") as scratch:
        seeded = await _seed(scratch.sessions)
        changes = [
            {"op": "set", "target": "persona", "value": "You answer in one line."},
            {"op": "pin", "target": f"prompt:{seeded.prompt_id}", "value": 1},
            {"op": "set", "target": f"skill:{seeded.skill_id}", "value": "Sort by asset value."},
            {"op": "set", "target": "temperature", "value": 0.2},
        ]
        async with _client(scratch.sessions, seeded.admin) as client:
            variant_id = await _variant(client, seeded, "Terse", changes)
            response = await client.post(_url(seeded, "/trigger"), json={"trials": 1})
            # Edited after the launch: its runs keep the variant they were created with (D7).
            await client.patch(_url(seeded, f"/variants/{variant_id}"), json={"changes": COOLER})
        assert response.status_code == 200, response.text
        for run in await _runs(scratch.sessions, seeded.evaluation_id):
            async with scratch.sessions() as db:
                await ee.execute_evaluation_run(db, str(run.id))
        runs = await _runs(scratch.sessions, seeded.evaluation_id)
        async with scratch.sessions() as db:
            results = list((await db.execute(select(EvaluationResult))).scalars())

    assert {run.status for run in runs} == {"completed"}, [run.error for run in runs]
    assert len(calls.agent) == len(results) == 4
    assert {result.is_reused for result in results} == {False}
    # Each run answers its two entries in turn: the calls follow the runs in order.
    overrides = {run.variant_id is not None: [] for run in runs}
    for run, (_, call) in zip([run for run in runs for _ in range(2)], calls.agent, strict=True):
        overrides[run.variant_id is not None].append(call)
    reference, variant = overrides[False][0], overrides[True][0]
    assert reference.get("persona", PERSONA) == PERSONA and "skill_substitutes" not in reference
    assert variant["persona"] == "You answer in one line."
    assert variant["temperature"] == 0.2
    assert "Write long paragraphs." in variant["prompt_fragment"]
    assert "Write short paragraphs." not in variant["prompt_fragment"]
    substitute = variant["skill_substitutes"][str(seeded.skill_id)]
    assert (substitute.name, substitute.description, substitute.content) == (
        "Triage",
        "Sort the alerts.",
        "Sort by asset value.",
    )
    # The same entry, the same versions: only the variant tells the two answers apart (D10).
    fingerprints = {(r.run_id, r.entry_id): r.input_fingerprint for r in results}
    for entry_id in {r.entry_id for r in results}:
        assert len({fp for (_, entry), fp in fingerprints.items() if entry == entry_id}) == 2


async def test_a_variant_whose_pinned_version_is_gone_fails_its_run_and_names_it(monkeypatch):
    _stub_runs(monkeypatch)
    async with _scratch("variant_launch_gone") as scratch:
        seeded = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seeded.admin) as client:
            await _variant(
                client, seeded, "Older triage", [{"op": "pin", "target": f"skill:{seeded.skill_id}", "value": 1}]
            )
            response = await client.post(_url(seeded, "/trigger"), json={"trials": 1})
        assert response.status_code == 200, response.text
        async with scratch.sessions() as db:
            await db.execute(
                SkillVersion.__table__.delete().where(
                    SkillVersion.skill_id == seeded.skill_id, SkillVersion.version_number == 1
                )
            )
            await db.commit()
        for run in await _runs(scratch.sessions, seeded.evaluation_id):
            async with scratch.sessions() as db:
                await ee.execute_evaluation_run(db, str(run.id))
        runs = await _runs(scratch.sessions, seeded.evaluation_id)

    failed = next(run for run in runs if run.variant_id is not None)
    assert failed.status == "failed"
    assert failed.error == f"Variant 'Older triage' cannot run: Skill {seeded.skill_id} has no version 1 any more"
    assert next(run for run in runs if run.variant_id is None).status == "completed"


async def test_the_agent_tool_launches_the_agent_as_configured_only():
    """The tool names no variant nor trial yet (6.6): it never runs one it was not asked for."""
    async with _scratch("variant_launch_tool") as scratch:
        seeded = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seeded.admin) as client:
            await _variant(client, seeded, "Cooler", COOLER)
        _, executor = build_evaluation_tools(None, str(seeded.admin.id), include_withheld=True)
        await executor.execute_tool(
            ToolCall(
                id=str(uuid.uuid4()), name="trigger_evaluation", arguments={"evaluation_id": str(seeded.evaluation_id)}
            )
        )
        runs = await _runs(scratch.sessions, seeded.evaluation_id)

    assert [(run.variant_id, run.trial_index) for run in runs] == [(None, 0)]


async def test_a_variant_run_gives_no_trajectories():
    async with _scratch("variant_launch_trajectories") as scratch:
        seeded = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seeded.admin) as client:
            await _variant(client, seeded, "Cooler", COOLER)
            await client.post(_url(seeded, "/trigger"), json={"trials": 1})
        runs = await _runs(scratch.sessions, seeded.evaluation_id)
        variant_run = next(run for run in runs if run.variant_id is not None)
        reference = next(run for run in runs if run.variant_id is None)
        async with scratch.sessions() as db:
            with pytest.raises(trajectories.TrajectoryBuildError, match="placebo arms and variants do not"):
                await trajectories._runs(db, [variant_run.id])
            assert [run.id for run in await trajectories._runs(db, [reference.id])] == [reference.id]


async def test_deleting_a_variant_leaves_its_runs_their_snapshot():
    async with _scratch("variant_launch_delete") as scratch:
        seeded = await _seed(scratch.sessions)
        async with _client(scratch.sessions, seeded.admin) as client:
            variant_id = await _variant(client, seeded, "Cooler", COOLER)
            await client.post(_url(seeded, "/trigger"), json={"trials": 1})
            deleted = await client.delete(_url(seeded, f"/variants/{variant_id}"))
        runs = await _runs(scratch.sessions, seeded.evaluation_id)
        async with scratch.sessions() as db:
            left = (await db.execute(select(EvaluationVariant))).scalars().all()

    assert deleted.status_code == 204
    assert left == []
    assert [run.variant_snapshot for run in runs if run.variant_id is not None] == [
        {"name": "Cooler", "revision": 1, "changes": COOLER}
    ]
