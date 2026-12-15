"""A dataset built from agent runs is for training only: no evaluation uses it.

``services/evaluation/training/dataset_use.py``: the dataset payloads flag it
(``for_training``), linking it to an evaluation is refused, on the link route and
when an evaluation is created, and an evaluation that linked one before the rule
does not launch. An ordinary dataset is untouched.
"""

from __future__ import annotations

import uuid

import app.models  # noqa: F401 - register model metadata
import pytest
from app.api.v1 import datasets as datasets_api
from app.api.v1 import evaluations as evaluations_api
from app.api.v1.schemas.evaluation import CreateEvaluationRequest
from app.models.dataset import Dataset, EvaluationDataset
from app.models.dataset_trajectory import DatasetTrajectory
from app.models.evaluation import Evaluation
from app.models.user import User
from app.services.evaluation.launch import LaunchRefusedError, check_launchable
from app.services.evaluation.training.dataset_use import (FOR_TRAINING_ONLY,
                                                          refusal)
from fastapi import HTTPException
from sqlalchemy import select
from tests.scratch_database import ALL_TABLES, scratch_database


def test_the_refusal_names_each_dataset_for_training_only():
    one, two = uuid.uuid4(), uuid.uuid4()
    assert refusal([]) is None
    assert refusal([(one, "Triage runs")]) == f"The dataset Triage runs is {FOR_TRAINING_ONLY}"
    assert refusal([(one, "Triage runs"), (two, "Phishing runs")]) == (
        f"The datasets Triage runs, Phishing runs are {FOR_TRAINING_ONLY}"
    )


@pytest.fixture(autouse=True)
def _stub_audit_and_groups(monkeypatch):
    async def _no_groups(_db, _uid):
        return []

    async def _no_audit(*_a, **_k):
        return None

    for module in (datasets_api, evaluations_api):
        monkeypatch.setattr(module, "get_user_group_ids", _no_groups)
        monkeypatch.setattr(module, "log_audit", _no_audit)


async def _seed(s):
    admin = User(email="a@x.io", full_name="Admin", hashed_password="x", role="admin")
    s.add(admin)
    await s.flush()
    runs = Dataset(name="Triage runs", family="PROSE", user_id=admin.id)
    golden = Dataset(name="Golden", family="PROSE", user_id=admin.id)
    s.add_all([runs, golden])
    await s.flush()
    s.add(DatasetTrajectory(dataset_id=runs.id, messages=[{"role": "user", "content": "Triage"}], tools=[]))
    await s.commit()
    return admin, runs, golden


@pytest.mark.integration
async def test_a_dataset_built_from_agent_runs_is_flagged_and_never_linked():
    async with scratch_database("fortraining", tables=ALL_TABLES, extensions=("vector",)) as scratch:
        async with scratch.sessions() as s:
            admin, runs, golden = await _seed(s)

            assert (await datasets_api._build_dataset_response(s, runs))["for_training"] is True
            assert (await datasets_api._build_dataset_response(s, golden))["for_training"] is False

            evaluation = Evaluation(name="Eval", family="PROSE", user_id=admin.id)
            s.add(evaluation)
            await s.commit()
            with pytest.raises(HTTPException) as linked:
                await datasets_api.link_dataset_to_evaluation(
                    dataset_id=str(runs.id), evaluation_id=str(evaluation.id), user=admin, db=s, _ai_gate=None
                )
            assert linked.value.status_code == 409
            assert linked.value.detail == f"The dataset Triage runs is {FOR_TRAINING_ONLY}"
            # The ordinary dataset still links.
            await datasets_api.link_dataset_to_evaluation(
                dataset_id=str(golden.id), evaluation_id=str(evaluation.id), user=admin, db=s, _ai_gate=None
            )

        async with scratch.sessions() as s:
            body = CreateEvaluationRequest(
                name="New", family="PROSE", scorer_selection=[], dataset_ids=[str(golden.id), str(runs.id)]
            )
            with pytest.raises(HTTPException) as created:
                await evaluations_api.create_evaluation(body=body, user=admin, db=s, _agentic_gate=None)
            assert created.value.status_code == 409
            assert "Triage runs" in created.value.detail


@pytest.mark.integration
async def test_an_evaluation_that_linked_one_before_the_rule_does_not_launch():
    async with (
        scratch_database("fortraininglaunch", tables=ALL_TABLES, extensions=("vector",)) as scratch,
        scratch.sessions() as s,
    ):
        admin, runs, golden = await _seed(s)
        legacy = Evaluation(name="Legacy", family="PROSE", user_id=admin.id)
        clean = Evaluation(name="Clean", family="PROSE", user_id=admin.id)
        s.add_all([legacy, clean])
        await s.flush()
        s.add_all(
            [
                EvaluationDataset(evaluation_id=legacy.id, dataset_id=golden.id, position=0),
                EvaluationDataset(evaluation_id=legacy.id, dataset_id=runs.id, position=1),
                EvaluationDataset(evaluation_id=clean.id, dataset_id=golden.id, position=0),
            ]
        )
        await s.commit()

        with pytest.raises(LaunchRefusedError) as refused:
            await check_launchable(s, legacy)
        assert refused.value.status_code == 409
        assert refused.value.detail == f"The dataset Triage runs is {FOR_TRAINING_ONLY}"
        await check_launchable(s, clean)

        linked = await datasets_api.list_evaluation_datasets(evaluation_id=str(legacy.id), user=admin, db=s)
        assert {row["dataset_name"]: row["for_training"] for row in linked} == {"Golden": False, "Triage runs": True}

        # Unlinked, it launches.
        await s.execute(
            EvaluationDataset.__table__.delete().where(
                EvaluationDataset.evaluation_id == legacy.id, EvaluationDataset.dataset_id == runs.id
            )
        )
        await s.commit()
        await check_launchable(s, legacy)
        assert (
            await s.execute(select(EvaluationDataset.dataset_id).where(EvaluationDataset.evaluation_id == legacy.id))
        ).scalars().all() == [golden.id]
