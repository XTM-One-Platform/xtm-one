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

"""Training data from a dataset version: the split, and the JSONL rows.

The split is frozen when the job is created, over the frozen entries of the
version the job pins (``dataset_versioning``): a later edit of the dataset
changes neither the rows nor which entries are held out. The order is a hash
of the seed and the entry, so the same seed always holds out the same entries.

Rows are the trainer's shapes (``apps/trainer/src/xtm_one_trainer/data.py``):

* SFT, one row per entry with a prompt: ``{"messages": [system?, user,
  assistant]}``, the answer the entry's expected answer. A STIX_BUNDLE or
  STRUCTURED_JSON answer is re-serialised as compact JSON with sorted keys, so
  the model learns one spelling of the same object.
* DPO, one row per entry an evaluation run answered at or below
  ``dpo_max_score``: the expected answer chosen, the run's answer rejected.

* SFT, an entry that holds a **trajectory** (``trajectories.py``): the whole
  agent run, ``{"messages": [...], "tools": [...]}``, with the tool calls and
  the tool results. Which entries hold one is frozen with the split
  (``trajectory_ids``): the job's rows are ``trajectory`` as soon as one does.

An entry without an input prompt (files only) is left out: the trainer reads
text, not files.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.models.dataset import Dataset
from app.models.dataset_version import DatasetVersionEntry
from app.models.evaluation import EvaluationResult
from app.models.training import TrainingJob
from app.services.evaluation.dataset_versioning import (bump_version,
                                                        get_version,
                                                        load_version_entries)
from app.services.evaluation.metric_package.families import (STIX_BUNDLE,
                                                             STRUCTURED_JSON)
from app.services.evaluation.training.trajectories import (
    frozen_trajectory_ids, trajectory_rows)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: Default ceiling of a rejected answer's score (0-100) for DPO.
DEFAULT_DPO_MAX_SCORE = 50.0
_JSON_FAMILIES = (STIX_BUNDLE, STRUCTURED_JSON)


class TrainingDataError(ValueError):
    """The data cannot make a training set; the message says why."""


#: What a job's rows are: one answer each, or whole agent runs.
SINGLE_TURN = "single_turn"
TRAJECTORY = "trajectory"


@dataclass
class Split:
    dataset_version: int
    train: list[str]
    eval: list[str]
    #: ``{version entry id: trajectory id}`` of the entries that train as a whole agent run.
    trajectories: dict[str, str] = field(default_factory=dict)


def rows_kind(job: TrainingJob) -> str:
    """``trajectory`` when an entry of the job trains as a whole agent run."""
    return TRAJECTORY if job.trajectory_ids else SINGLE_TURN


def split_entries(entry_ids: list[str], eval_ratio: float, seed: int) -> tuple[list[str], list[str]]:
    """``(train, eval)``: a seeded, order-independent split; at least one train entry."""
    ranked = sorted(entry_ids, key=lambda i: hashlib.sha256(f"{seed}:{i}".encode()).hexdigest())
    held_out = round(len(ranked) * eval_ratio)
    held_out = min(held_out, max(0, len(ranked) - 1))
    return ranked[held_out:], ranked[:held_out]


def target_text(family: str | None, expected: str) -> str:
    """The answer the model learns: JSON families in one canonical spelling."""
    if family in _JSON_FAMILIES:
        try:
            return json.dumps(json.loads(expected), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        except ValueError:
            return expected
    return expected


def _prompt_messages(system_prompt: str | None, prompt: str) -> list[dict[str, str]]:
    messages = []
    if system_prompt and system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    return messages


def sft_row(system_prompt: str | None, family: str | None, entry: DatasetVersionEntry) -> dict[str, Any]:
    return {
        "messages": [
            *_prompt_messages(system_prompt, entry.input_prompt or ""),
            {"role": "assistant", "content": target_text(family, entry.expected_answer)},
        ]
    }


def dpo_row(system_prompt: str | None, family: str | None, entry: DatasetVersionEntry, rejected: str) -> dict[str, Any]:
    return {
        "prompt": _prompt_messages(system_prompt, entry.input_prompt or ""),
        "chosen": [{"role": "assistant", "content": target_text(family, entry.expected_answer)}],
        "rejected": [{"role": "assistant", "content": rejected}],
    }


async def freeze_split(db: AsyncSession, dataset: Dataset, eval_ratio: float, seed: int, method: str = "sft") -> Split:
    """Pin the dataset's current version (cutting one if it has none) and split it.

    An SFT job also freezes which entries hold a trajectory; a DPO job trains
    on an answer and its rejected twin, never on a run.
    """
    if (dataset.current_version or 0) == 0:
        await bump_version(db, dataset)
    version = await get_version(db, dataset.id, dataset.current_version)
    if version is None:
        raise TrainingDataError("The dataset has no version to train on.")
    entries = [e for e in await load_version_entries(db, version.id) if (e.input_prompt or "").strip()]
    if not entries:
        raise TrainingDataError("The dataset has no entry with an input prompt.")
    train, held_out = split_entries([str(e.id) for e in entries], eval_ratio, seed)
    trajectories = await frozen_trajectory_ids(db, train + held_out) if method == "sft" else {}
    return Split(dataset_version=dataset.current_version, train=train, eval=held_out, trajectories=trajectories)


async def _entries(db: AsyncSession, ids: list[str]) -> list[DatasetVersionEntry]:
    if not ids:
        return []
    uuids = [uuid.UUID(i) for i in ids]
    result = await db.execute(
        select(DatasetVersionEntry).where(DatasetVersionEntry.id.in_(uuids)).order_by(DatasetVersionEntry.position)
    )
    return list(result.scalars().all())


async def _rejected_answers(db: AsyncSession, run_id: uuid.UUID, max_score: float) -> dict[str, str]:
    """``{version_entry_id: answer}`` of the run's answers at or below ``max_score``."""
    result = await db.execute(
        select(EvaluationResult.version_entry_id, EvaluationResult.agent_output, EvaluationResult.score).where(
            EvaluationResult.run_id == run_id,
            EvaluationResult.version_entry_id.is_not(None),
            EvaluationResult.score <= max_score,
        )
    )
    answers: dict[str, str] = {}
    for entry_id, answer, _score in result.all():
        if answer and answer.strip():
            answers[str(entry_id)] = answer
    return answers


async def build_rows(db: AsyncSession, job: TrainingJob, split: str) -> list[dict[str, Any]]:
    """The rows of one split (``train`` or ``eval``) of a job.

    A held-out row names its entry (``id``, the frozen entry's id): the
    trainer's answers to it come back under that id, to be scored in an
    evaluation (#3873). The trainer reads the row's own fields only.
    """
    ids = list(job.train_entry_ids if split == "train" else job.eval_entry_ids)
    entries = await _entries(db, ids)
    if job.method == "sft":
        frozen = dict(job.trajectory_ids or {})
        runs = await trajectory_rows(db, [frozen[str(e.id)] for e in entries if str(e.id) in frozen])
        pairs = []
        for entry in entries:
            trajectory_id = frozen.get(str(entry.id))
            if trajectory_id is None:
                pairs.append((entry, sft_row(job.system_prompt, job.dataset_family, entry)))
            elif trajectory_id in runs:
                pairs.append((entry, runs[trajectory_id]))
            else:
                # Never the entry's single-turn row instead: the job would train another task.
                raise TrainingDataError("A trajectory this job trains on is no longer stored.")
    else:
        if job.source_run_id is None:
            raise TrainingDataError("A DPO job needs an evaluation run whose answers are the rejected side.")
        rejected = await _rejected_answers(
            db, job.source_run_id, job.dpo_max_score if job.dpo_max_score is not None else DEFAULT_DPO_MAX_SCORE
        )
        pairs = []
        for entry in entries:
            answer = rejected.get(str(entry.id))
            if answer is None:
                continue
            if target_text(job.dataset_family, answer) == target_text(job.dataset_family, entry.expected_answer):
                continue
            pairs.append((entry, dpo_row(job.system_prompt, job.dataset_family, entry, answer)))
    if split == "eval":
        return [{"id": str(entry.id), **row} for entry, row in pairs]
    return [row for _, row in pairs]


def to_jsonl(rows: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")
