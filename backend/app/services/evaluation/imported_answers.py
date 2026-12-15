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

"""Answers produced outside the platform, imported and scored (#2508).

An ``imported_answers`` subject stands for the way people work without an
agent in a vendor's chat application: its own instructions, tools and reading
of the document, which no API call reproduces. Its answers are collected by
hand and imported; nothing runs. Each import becomes one run on the dataset
versions it pins, whose stored answers the rescore path scores
(``score_stored_result``): the judge, the extraction and the family's quality
metrics, as for any subject. Performance is not measured: the run abstains
from Overall Performance.

An entry is named by its dataset and position, as the answer sheet lists it.
The sheet reads the live entries, which are the content the import's pin
freezes: every entry write cuts a new version (``dataset_versioning``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.models.dataset import Dataset, DatasetEntry, EvaluationDataset
from app.models.dataset_version import DatasetVersion, DatasetVersionEntry
from app.models.evaluation import (EXTERNAL_KIND_IMPORTED_ANSWERS, Evaluation,
                                   EvaluationExternalSubject, EvaluationResult,
                                   EvaluationRun)
from app.services.evaluation.constants import IMPORTED_ANSWERS_EXECUTION_MODE
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession


class ImportRefusedError(Exception):
    """An import that cannot be stored as it is, with the status its route answers."""

    def __init__(self, detail: str, status_code: int = 422) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


@dataclass(frozen=True)
class ImportedAnswer:
    dataset_id: uuid.UUID
    position: int
    answer: str


async def answer_sheet(db: AsyncSession, evaluation: Evaluation) -> list[dict[str, Any]]:
    """Every entry an import can answer, in the evaluation's order: dataset, then position.

    Each carries what a person hands the chat application: the prompt and the
    names of the entry's files.
    """
    from app.models.file_attachment import FileAttachment

    rows = (
        await db.execute(
            select(DatasetEntry, Dataset.name)
            .join(EvaluationDataset, EvaluationDataset.dataset_id == DatasetEntry.dataset_id)
            .join(Dataset, Dataset.id == DatasetEntry.dataset_id)
            .where(EvaluationDataset.evaluation_id == evaluation.id)
            .order_by(EvaluationDataset.position, DatasetEntry.position)
        )
    ).all()
    file_ids = {uuid.UUID(str(fid)) for entry, _ in rows for fid in (entry.file_ids or [])}
    names: dict[str, str] = {}
    if file_ids:
        names = {
            str(fid): filename
            for fid, filename in (
                await db.execute(
                    select(FileAttachment.id, FileAttachment.filename).where(FileAttachment.id.in_(file_ids))
                )
            ).all()
        }
    return [
        {
            "dataset_id": str(entry.dataset_id),
            "dataset_name": dataset_name,
            "position": entry.position,
            "description": entry.description,
            "input_prompt": entry.input_prompt or "",
            "files": [{"id": str(fid), "filename": names.get(str(fid), "")} for fid in (entry.file_ids or [])],
        }
        for entry, dataset_name in rows
    ]


async def import_answers(
    db: AsyncSession,
    evaluation: Evaluation,
    subject: EvaluationExternalSubject,
    *,
    label: str,
    answers: list[ImportedAnswer],
) -> EvaluationRun:
    """Store *answers* as one run of *subject*, then stage its scoring.

    The run pins the evaluation's dataset versions, as a launch does, and
    stores one result per answer; ``completed_entries`` counts the answers, so
    a partial import shows what it left out. Its scoring is a rescore staged in
    this transaction: the run reads ``running`` until it is scored, then
    ``completed``. *label* says where the answers come from, in ``model_id``.
    Refuses (``ImportRefusedError``) a subject of another kind, a blank or
    duplicate answer, and an entry the pinned versions do not hold. Nothing is
    committed.
    """
    from app.services.evaluation import dataset_versioning
    from app.services.evaluation_engine import (AVAILABLE_TOOLS_KEY,
                                                stage_rescore_execution)

    if subject.kind != EXTERNAL_KIND_IMPORTED_ANSWERS:
        raise ImportRefusedError("Answers are imported for an imported-answers subject only.")
    if not answers:
        raise ImportRefusedError("No answer to import.")
    seen: set[tuple[uuid.UUID, int]] = set()
    for answer in answers:
        key = (answer.dataset_id, answer.position)
        if key in seen:
            raise ImportRefusedError(f"Two answers for entry {answer.position} of dataset {answer.dataset_id}.")
        seen.add(key)
        if not answer.answer.strip():
            raise ImportRefusedError(f"The answer for entry {answer.position} of dataset {answer.dataset_id} is blank.")

    pinned = await dataset_versioning.pin_evaluation_versions(db, evaluation.id)
    if not pinned:
        raise ImportRefusedError("No dataset entries", status_code=400)
    frozen = {
        (dataset_id, entry.position): entry
        for entry, dataset_id in (
            await db.execute(
                select(DatasetVersionEntry, DatasetVersion.dataset_id)
                .join(DatasetVersion, DatasetVersion.id == DatasetVersionEntry.version_id)
                .where(
                    tuple_(DatasetVersion.dataset_id, DatasetVersion.version_number).in_(
                        [(uuid.UUID(dataset_id), version) for dataset_id, version in pinned.items()]
                    )
                )
            )
        ).all()
    }
    unknown = sorted(f"entry {position} of dataset {dataset_id}" for dataset_id, position in seen - set(frozen))
    if unknown:
        raise ImportRefusedError("These entries are not in the evaluation's datasets: " + ", ".join(unknown))

    now = datetime.now(UTC)
    run = EvaluationRun(
        evaluation_id=evaluation.id,
        external_subject_id=subject.id,
        model_id=label,
        is_default_model=False,
        status="running",
        trigger_reason="manual",
        total_entries=len(frozen),
        completed_entries=len(answers),
        pinned_dataset_versions=pinned,
        execution_mode=IMPORTED_ANSWERS_EXECUTION_MODE,
        apply_prompt_guards=False,
        require_tool_approval=False,
        started_at=now,
        completed_at=now,
        # An import is a launch of its own.
        launch_id=uuid.uuid4(),
    )
    db.add(run)
    await db.flush()
    for answer in answers:
        entry = frozen[(answer.dataset_id, answer.position)]
        db.add(
            EvaluationResult(
                run_id=run.id,
                entry_id=entry.entry_id,
                version_entry_id=entry.id,
                agent_output=answer.answer,
                score=0,
                sub_scores={},
                # No tool offered here: the judge grades the answer, not the
                # application's unseen tool use.
                execution_details={"execution_mode": IMPORTED_ANSWERS_EXECUTION_MODE, AVAILABLE_TOOLS_KEY: []},
            )
        )
    await db.flush()
    execution = await stage_rescore_execution(
        db, str(evaluation.id), [str(run.id)], previous_statuses={str(run.id): "completed"}
    )
    run.owner_execution_id = execution.id
    return run
