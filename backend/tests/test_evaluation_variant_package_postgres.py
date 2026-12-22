"""An evaluation package carries its variants, their runs and every trial, on real PostgreSQL.

dev-docs/evaluation-variants.md, section 5; dev-docs/reference/evaluations.md §11.
The export writes each variant beside its agent's index, and each run its trial,
its variant's index and the variant as it ran; a deleted variant's runs stay
apart under a ``deleted`` entry. The import recreates the variants on the
imported agents, drops and lists each change that names the exporting
instance or that the imported agent refuses, and refuses a malformed package
before anything is written.
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.evaluation import Evaluation, EvaluationRun, EvaluationVariant
from app.models.prompt_version import PromptVersion
from app.models.skill_version import SkillVersion
from app.services.evaluation.variants.ops import check_changes
from app.services.evaluation.variants.package import travelling_changes
from tests.test_evaluation_placebo_runs_postgres import (
    _client,
    _count,
    _no_wake,  # noqa: F401 - autouse fixture
    _scratch,
    _seed,
)

pytestmark = pytest.mark.integration

COOLER = [{"op": "set", "target": "temperature", "value": 0.2}]
GONE = {"name": "Gone", "revision": 2, "changes": [{"op": "set", "target": "reasoning_effort", "value": "low"}]}


def _url(seeded, path: str = "") -> str:
    return f"/api/v1/evaluations/{seeded.evaluation_id}{path}"


async def _variants_and_runs(scratch):
    """The placebo suite's evaluation, five variants, and one launch: the reference, Cooler and a deleted variant, two trials each."""
    seeded = await _seed(scratch.sessions, config=None)
    async with scratch.sessions() as db:
        db.add_all(
            [
                PromptVersion(prompt_id=seeded.prompt_id, version_number=1, content="Write long paragraphs."),
                PromptVersion(prompt_id=seeded.prompt_id, version_number=2, content="Write short paragraphs."),
                SkillVersion(skill_id=seeded.skill_id, version_number=1, content="Sort by date."),
                SkillVersion(skill_id=seeded.skill_id, version_number=2, content="Sort by severity first."),
            ]
        )
        await db.commit()
    variants = {
        "Cooler": (COOLER, True),
        "No skills": ([{"op": "remove", "target": "skills"}], True),
        "Older style": (
            [
                {"op": "pin", "target": f"prompt:{seeded.prompt_id}", "value": 1},
                {"op": "set", "target": "temperature", "value": 0.5},
            ],
            True,
        ),
        "Older triage": ([{"op": "pin", "target": f"skill:{seeded.skill_id}", "value": 1}], True),
        "Careful": ([{"op": "set", "target": "guardrails", "value": "Never close an alert."}], False),
    }
    ids = {}
    async with _client(scratch.sessions, seeded.admin) as client:
        for name, (changes, enabled) in variants.items():
            response = await client.post(
                _url(seeded, "/variants"),
                json={"agent_id": str(seeded.agent_id), "name": name, "changes": changes, "enabled": enabled},
            )
            assert response.status_code == 201, response.text
            ids[name] = uuid.UUID(response.json()["id"])
    launch_id, gone_id, start = uuid.uuid4(), uuid.uuid4(), datetime.now(UTC)
    cells = [(None, None), (ids["Cooler"], {"name": "Cooler", "revision": 1, "changes": COOLER}), (gone_id, GONE)]
    async with scratch.sessions() as db:
        for trial in range(2):
            for position, (variant_id, snapshot) in enumerate(cells):
                db.add(
                    EvaluationRun(
                        evaluation_id=seeded.evaluation_id,
                        agent_id=seeded.agent_id,
                        model_id="gpt-4o",
                        status="completed",
                        trigger_reason="manual",
                        launch_id=launch_id,
                        trial_index=trial,
                        variant_id=variant_id,
                        variant_snapshot=snapshot,
                        created_at=start + timedelta(seconds=3 * trial + position),
                    )
                )
        await db.commit()
    return seeded


async def _imported_runs(sessions, evaluation_id) -> list[EvaluationRun]:
    async with sessions() as db:
        return list(
            (
                await db.execute(
                    select(EvaluationRun)
                    .where(EvaluationRun.evaluation_id == evaluation_id)
                    .order_by(EvaluationRun.created_at)
                )
            ).scalars()
        )


async def test_a_package_carries_the_variants_and_every_run_of_their_launch():
    async with _scratch("variant_package_round_trip") as scratch:
        seeded = await _variants_and_runs(scratch)
        async with _client(scratch.sessions, seeded.admin) as client:
            exported = await client.get(_url(seeded, "/export"))
            assert exported.status_code == 200, exported.text
            imported = await client.post(
                "/api/v1/evaluations/import", files={"file": ("e.zip", exported.content, "application/zip")}
            )
        assert imported.status_code == 201, imported.text
        new_id = uuid.UUID(imported.json()["id"])
        async with scratch.sessions() as db:
            recreated = list(
                (
                    await db.execute(
                        select(EvaluationVariant)
                        .where(EvaluationVariant.evaluation_id == new_id)
                        .order_by(EvaluationVariant.position)
                    )
                ).scalars()
            )
        runs = await _imported_runs(scratch.sessions, new_id)

    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        definition = json.loads(archive.read("evaluation.json"))
    assert [(v["name"], v.get("deleted", False)) for v in definition["variants"]] == [
        ("Cooler", False),
        ("No skills", False),
        ("Older style", False),
        ("Older triage", False),
        ("Careful", False),
        ("Gone", True),
    ]
    assert [(run["trial_index"], run["variant_index"]) for run in definition["evaluation_runs"]] == [
        (0, None),
        (0, 0),
        (0, 5),
        (1, None),
        (1, 0),
        (1, 5),
    ]
    assert definition["evaluation_runs"][2]["variant_snapshot"] == GONE

    # What names the exporting instance, or what the imported agent refuses, is dropped and said.
    new_agent_id = uuid.UUID(imported.json()["agent_ids"][0])
    assert [(v.name, v.changes, v.enabled, v.agent_id) for v in recreated] == [
        ("Cooler", COOLER, True, new_agent_id),
        ("No skills", [{"op": "remove", "target": "skills"}], True, new_agent_id),
        ("Older style", [{"op": "set", "target": "temperature", "value": 0.5}], True, new_agent_id),
        ("Careful", [{"op": "set", "target": "guardrails", "value": "Never close an alert."}], False, new_agent_id),
    ]
    assert imported.json()["warnings"] == [
        f"Variant 'Older style' of agent 'Analyst': change 'prompt:{seeded.prompt_id}' was dropped: "
        "it names a Prompt of the exporting instance",
        f"Variant 'Older triage' of agent 'Analyst': change 'skill:{seeded.skill_id}' was dropped: "
        "it names a skill of the exporting instance",
        "Variant 'Older triage' of agent 'Analyst' was not imported: none of its changes applies here",
    ]

    # Every run of the launch, under one launch of the import, each with its trial and variant.
    cooler_id = recreated[0].id
    assert len({run.launch_id for run in runs}) == 1
    assert [run.trial_index for run in runs] == [0, 0, 0, 1, 1, 1]
    assert [run.variant_id for run in runs[:2]] == [None, cooler_id]
    assert runs[4].variant_id == cooler_id
    # The deleted variant's runs stay together, apart from every variant created here.
    assert runs[2].variant_id == runs[5].variant_id
    assert runs[2].variant_id not in {None, *(v.id for v in recreated)}
    assert [run.variant_snapshot for run in runs[1:3]] == [{"name": "Cooler", "revision": 1, "changes": COOLER}, GONE]


async def test_a_variant_the_imported_agent_refuses_is_dropped_and_said():
    """A change saving would refuse on the imported agent is not created: here, the agent already runs at 0.2."""
    async with _scratch("variant_package_agent_refuses") as scratch:
        seeded = await _variants_and_runs(scratch)
        async with _client(scratch.sessions, seeded.admin) as client:
            exported = await client.get(_url(seeded, "/export"))
        package = _rewritten(exported.content, lambda member, data: _agent_temperature(member, data, 0.2))
        async with _client(scratch.sessions, seeded.admin) as client:
            imported = await client.post(
                "/api/v1/evaluations/import", files={"file": ("e.zip", package, "application/zip")}
            )

    assert imported.status_code == 201, imported.text
    assert (
        "Variant 'Cooler' of agent 'Analyst': change 'temperature' was dropped: "
        "The agent already runs at temperature 0.2"
    ) in imported.json()["warnings"]
    assert (
        "Variant 'Cooler' of agent 'Analyst' was not imported: none of its changes applies here"
        in (imported.json()["warnings"])
    )


async def test_a_run_s_snapshot_is_imported_as_it_ran_even_when_the_catalog_no_longer_takes_it():
    """A snapshot is read, never replayed: only its shape is checked, so an older package still imports."""
    retired = {"name": "Cooler", "revision": 1, "changes": [{"op": "set", "target": "retired_setting", "value": 1}]}
    async with _scratch("variant_package_retired_change") as scratch:
        seeded = await _variants_and_runs(scratch)
        async with _client(scratch.sessions, seeded.admin) as client:
            exported = await client.get(_url(seeded, "/export"))
        package = _rewritten(exported.content, lambda member, data: _snapshots(member, data, retired))
        async with _client(scratch.sessions, seeded.admin) as client:
            imported = await client.post(
                "/api/v1/evaluations/import", files={"file": ("e.zip", package, "application/zip")}
            )
        assert imported.status_code == 201, imported.text
        runs = await _imported_runs(scratch.sessions, uuid.UUID(imported.json()["id"]))

    assert [run.variant_snapshot for run in runs if run.variant_snapshot] == [retired] * 4


def _snapshots(member: str, data: dict, snapshot: dict) -> dict:
    if member != "evaluation.json":
        return data
    runs = [
        {**run, "variant_snapshot": snapshot} if run.get("variant_snapshot") else run for run in data["evaluation_runs"]
    ]
    return {**data, "evaluation_runs": runs}


def _agent_temperature(member: str, data: dict, value: float) -> dict:
    return (
        {**data, "agent": {**data["agent"], "temperature": value}}
        if member.startswith("dependencies/agents/")
        else data
    )


def _rewritten(package: bytes, rewrite) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(package)) as source, zipfile.ZipFile(buffer, "w") as target:
        for member in source.namelist():
            data = source.read(member)
            if member.endswith(".json"):
                data = json.dumps(rewrite(member, json.loads(data))).encode()
            target.writestr(member, data)
    return buffer.getvalue()


def _package(definition: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "evaluation.json",
            json.dumps({"version": 1, "export_type": "evaluation_package", **definition}),
        )
    return buffer.getvalue()


def _variant(index: int, name: str = "Cooler", agent_index: int = 0, changes=None) -> dict:
    return {"index": index, "agent_index": agent_index, "name": name, "changes": COOLER if changes is None else changes}


def _run(**fields) -> dict:
    return {"agent_index": 0, "model_id": "gpt-4o", **fields}


@pytest.mark.parametrize(
    ("definition", "detail"),
    [
        (
            {"variants": [_variant(0, changes=[{"op": "set", "target": "colour", "value": 1}])]},
            "variants.0",
        ),
        ({"variants": [_variant(0), _variant(1, name="cooler")]}, "agent 0 has two variants named 'cooler'"),
        ({"variants": [_variant(0), _variant(0, name="Other")]}, "variants: index 0 is used twice"),
        ({"variants": [_variant(0, name="As configured")]}, "names the agent as configured"),
        (
            {"variants": [_variant(0)], "evaluation_runs": [_run(variant_index=0)]},
            "carries both variant_index and variant_snapshot",
        ),
        (
            {
                "variants": [_variant(0, agent_index=1)],
                "evaluation_runs": [_run(variant_index=0, variant_snapshot={"name": "Cooler", "changes": COOLER})],
            },
            "variant_index 0 names no variant of its agent",
        ),
        ({"evaluation_runs": [_run(trial_index=30)]}, "trial_index"),
        (
            {
                "evaluation": {"name": "E", "execution_mode": "llm_only"},
                "variants": [_variant(0, changes=[{"op": "set", "target": "reasoning_effort", "value": "low"}])],
            },
            "variants.0",
        ),
    ],
    ids=[
        "unknown-target",
        "same-name",
        "same-index",
        "reference-label",
        "index-without-snapshot",
        "another-agent-s-variant",
        "trial-out-of-range",
        "llm-only",
    ],
)
async def test_a_malformed_package_is_refused_before_anything_is_written(definition, detail):
    async with _scratch("variant_package_refused") as scratch:
        seeded = await _seed(scratch.sessions, config=None)
        before = await _count(scratch.sessions, Evaluation)
        async with _client(scratch.sessions, seeded.admin) as client:
            response = await client.post(
                "/api/v1/evaluations/import",
                files={"file": ("e.zip", _package({"evaluation": {"name": "E"}, **definition}), "application/zip")},
            )

        assert response.status_code == 400, response.text
        assert detail in response.json()["detail"]
        assert await _count(scratch.sessions, Evaluation) == before


def test_a_change_naming_the_exporting_instance_does_not_travel():
    prompt, skill = uuid.uuid4(), uuid.uuid4()
    changes = check_changes(
        [
            {"op": "pin", "target": "persona", "value": 2},
            {"op": "set", "target": f"skill:{skill}", "value": "Sort."},
            {"op": "remove", "target": f"prompt:{prompt}"},
            {"op": "set", "target": "temperature", "value": 0.2},
            {"op": "set", "target": "guardrails", "value": "Never close an alert."},
        ]
    )

    kept, dropped = travelling_changes(changes)

    assert [change.target.key for change in kept] == ["temperature", "guardrails"]
    assert [(change.target.key, reason) for change, reason in dropped] == [
        ("persona", "it pins a persona version of the exporting instance"),
        (f"skill:{skill}", "it names a skill of the exporting instance"),
        (f"prompt:{prompt}", "it names a Prompt of the exporting instance"),
    ]
