# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Which datasets are for training only (#3919).

A dataset built from the traces of evaluation runs (``trajectories.build_dataset``)
holds agent runs (``dataset_trajectories``): copies of entries that evaluations
already score, kept for a training job to learn from. Evaluating it would score a
model on what it was trained on, so no evaluation links it and no launch or answer
import runs on it. Only ``build_dataset`` writes trajectories, always into a new
dataset, so the mark never appears on a dataset an evaluation already uses; a copy
or an export of the dataset leaves its trajectories behind and is an ordinary one.
Contract: ``dev-docs/training.md`` > Trajectories.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.models.dataset import Dataset, EvaluationDataset
from app.models.dataset_trajectory import DatasetTrajectory

#: Why a dataset built from agent runs is kept out of every evaluation.
FOR_TRAINING_ONLY = (
    "built from agent runs for training: evaluating one would score a model on what it "
    "was trained on. Evaluate the datasets the runs come from instead."
)


def for_training_clause(dataset_id: ColumnElement[uuid.UUID] | uuid.UUID) -> ColumnElement[bool]:
    """True for a dataset that holds agent runs: *dataset_id* is a column or an id."""
    return exists().where(DatasetTrajectory.dataset_id == dataset_id)


async def is_for_training(db: AsyncSession, dataset_id: uuid.UUID) -> bool:
    """Whether the dataset *dataset_id* is for training only."""
    return bool((await db.execute(select(for_training_clause(dataset_id)))).scalar())


async def training_datasets(db: AsyncSession, dataset_ids: Iterable[uuid.UUID]) -> list[tuple[uuid.UUID, str]]:
    """The datasets among *dataset_ids* that are for training only, as ``(id, name)``."""
    ids = list(dataset_ids)
    if not ids:
        return []
    rows = await db.execute(
        select(Dataset.id, Dataset.name)
        .where(Dataset.id.in_(ids), for_training_clause(Dataset.id))
        .order_by(Dataset.name)
    )
    return [(row.id, row.name) for row in rows]


async def evaluation_training_datasets(db: AsyncSession, evaluation_id: uuid.UUID) -> list[tuple[uuid.UUID, str]]:
    """The datasets for training only that *evaluation_id* links (links made before the rule)."""
    linked = select(EvaluationDataset.dataset_id).where(EvaluationDataset.evaluation_id == evaluation_id)
    return await training_datasets(db, (await db.execute(linked)).scalars().all())


def refusal(datasets: Iterable[tuple[uuid.UUID, str]]) -> str | None:
    """The refusal naming *datasets*, or ``None`` when there is none."""
    names = [name for _id, name in datasets]
    if not names:
        return None
    subject = f"The dataset {names[0]} is" if len(names) == 1 else f"The datasets {', '.join(names)} are"
    return f"{subject} {FOR_TRAINING_ONLY}"
