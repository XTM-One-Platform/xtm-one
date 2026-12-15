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

"""Scoring a trained model on the entries its job held out (#3873).

A job that names an evaluation (``evaluation_id``) asks the trainer to answer
every held-out entry twice once the adapter is saved: with the adapter
(``fine_tuned``) and with the base model alone (``base``). The answers come
back as ``answer`` events and wait on the job (``held_out_answers``). When the
job completes, each set becomes one run of an ``imported_answers`` subject of
that evaluation (``imported_answers.import_answers``), which the evaluation's
rescore scores with its extraction, family metrics and judge, as any subject.
The verdict compares the two runs entry by entry.

``held_out_scoring`` says where it stands:

* ``waiting``: asked, the job has not answered yet;
* ``scoring``: both runs are created, the rescore is scoring them;
* ``unanswered``: the job ended without answers (failed, cancelled, the
  trainer could not generate: ``error`` says why);
* ``failed``: the answers could not be imported (``error``).

Once ``scoring``, the state served (``summary``) is read from the runs
themselves: scored when both are ``completed``.
"""

from __future__ import annotations

import statistics
import uuid
from typing import Any

from app.models.dataset import EvaluationDataset
from app.models.dataset_version import DatasetVersion, DatasetVersionEntry
from app.models.evaluation import (EXTERNAL_KIND_IMPORTED_ANSWERS, Evaluation,
                                   EvaluationAgent, EvaluationExternalSubject,
                                   EvaluationResult, EvaluationRun)
from app.models.training import TrainingJob
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

SUBJECTS: tuple[str, ...] = ("fine_tuned", "base")
#: Longest answer kept, in characters: a runaway generation is cut, not stored whole.
MAX_ANSWER_CHARS = 200_000

# The verdict, from the per-entry score changes (fine-tuned minus base, in
# points of the evaluation's 0-100 score).
VERDICTS: tuple[str, ...] = ("much_better", "better", "similar", "worse", "chaotic")
#: A change of at least this many points, either way, counts as a swing.
SWING_POINTS = 15.0
#: Chaotic: at least this share of the entries swing up and as many swing down.
CHAOTIC_SHARE = 0.25
MUCH_BETTER_POINTS = 10.0
BETTER_POINTS = 2.0


class HeldOutError(ValueError):
    """The evaluation cannot score this job's held-out entries; the message says why."""


def verdict(pairs: list[tuple[float, float]]) -> dict[str, Any] | None:
    """``(fine_tuned, base)`` scores per entry -> the verdict and its figures.

    ``chaotic`` when at least a quarter of the entries gain 15 points or more
    while at least a quarter lose as much: the mean would hide that the model
    got better on some entries and broke on others. Otherwise the mean change
    decides: +10 much better, +2 better, -2 worse, in between similar.
    """
    if not pairs:
        return None
    deltas = [tuned - base for tuned, base in pairs]
    mean = statistics.fmean(deltas)
    up = sum(1 for d in deltas if d >= SWING_POINTS)
    down = sum(1 for d in deltas if d <= -SWING_POINTS)
    if up >= CHAOTIC_SHARE * len(deltas) and down >= CHAOTIC_SHARE * len(deltas):
        name = "chaotic"
    elif mean >= MUCH_BETTER_POINTS:
        name = "much_better"
    elif mean >= BETTER_POINTS:
        name = "better"
    elif mean <= -BETTER_POINTS:
        name = "worse"
    else:
        name = "similar"
    return {
        "verdict": name,
        "mean_delta": round(mean, 2),
        "entries": len(deltas),
        "improved": sum(1 for d in deltas if d > 0),
        "regressed": sum(1 for d in deltas if d < 0),
        "swings_up": up,
        "swings_down": down,
    }


async def evaluations_for_dataset(db: AsyncSession, dataset_id: uuid.UUID) -> list[Evaluation]:
    """The evaluations that score the dataset, newest first."""
    result = await db.execute(
        select(Evaluation)
        .join(EvaluationDataset, EvaluationDataset.evaluation_id == Evaluation.id)
        .where(EvaluationDataset.dataset_id == dataset_id)
        .order_by(Evaluation.created_at.desc())
    )
    return list(result.scalars().all())


async def check_evaluation(db: AsyncSession, evaluation_id: uuid.UUID, dataset_id: uuid.UUID | None) -> Evaluation:
    """The evaluation a job may score in: it exists and scores the job's dataset."""
    evaluation = await db.get(Evaluation, evaluation_id)
    if evaluation is None:
        raise HeldOutError("evaluation_id: no such evaluation.")
    linked = await db.scalar(
        select(EvaluationDataset.evaluation_id).where(
            EvaluationDataset.evaluation_id == evaluation_id, EvaluationDataset.dataset_id == dataset_id
        )
    )
    if linked is None:
        raise HeldOutError("evaluation_id: the evaluation does not score the job's dataset.")
    return evaluation


def ask(job: TrainingJob, evaluation_id: uuid.UUID | None) -> None:
    """Set or clear what the job is scored in, before it starts."""
    job.evaluation_id = evaluation_id
    job.held_out_answers = None
    job.held_out_scoring = {"status": "waiting"} if evaluation_id else None


def record_answer(job: TrainingJob, event: dict[str, Any]) -> None:
    """Keep one ``answer`` event's answer on the job, under its subject and entry."""
    subject, entry, answer = event.get("subject"), event.get("entry"), event.get("answer")
    if job.evaluation_id is None or subject not in SUBJECTS or not isinstance(entry, str):
        return
    if entry not in {str(i) for i in job.eval_entry_ids or []} or not isinstance(answer, str):
        return
    answers = {k: dict(v) for k, v in (job.held_out_answers or {}).items()}
    answers.setdefault(subject, {})[entry] = {"answer": answer[:MAX_ANSWER_CHARS], "cut": bool(event.get("cut"))}
    # A new dict: the JSON column is not mutation-tracked.
    job.held_out_answers = answers


async def _positions(db: AsyncSession, job: TrainingJob, pinned: dict[str, int]) -> dict[str, int]:
    """``{held-out version entry id: position}`` in the version the evaluation pins.

    The job froze its entries in its own dataset version; the evaluation scores
    the version it pins now. An entry is matched by its live entry, so an edit
    of the dataset since the job neither shifts nor loses it; one deleted since
    has no position.
    """
    version_number = pinned.get(str(job.dataset_id))
    if version_number is None:
        return {}
    held_out = (
        await db.execute(
            select(DatasetVersionEntry.id, DatasetVersionEntry.entry_id).where(
                DatasetVersionEntry.id.in_([uuid.UUID(str(i)) for i in job.eval_entry_ids or []])
            )
        )
    ).all()
    live_ids = {entry_id for _, entry_id in held_out if entry_id is not None}
    positions = {
        entry_id: position
        for entry_id, position in (
            await db.execute(
                select(DatasetVersionEntry.entry_id, DatasetVersionEntry.position)
                .join(DatasetVersion, DatasetVersion.id == DatasetVersionEntry.version_id)
                .where(
                    DatasetVersion.dataset_id == job.dataset_id,
                    DatasetVersion.version_number == version_number,
                    DatasetVersionEntry.entry_id.in_(live_ids),
                )
            )
        ).all()
    }
    return {str(vid): positions[eid] for vid, eid in held_out if eid in positions}


async def _subject(db: AsyncSession, evaluation: Evaluation, name: str) -> EvaluationExternalSubject:
    """The evaluation's imported-answers subject of that name, created and linked if new."""
    found = await db.scalar(
        select(EvaluationExternalSubject)
        .join(EvaluationAgent, EvaluationAgent.external_subject_id == EvaluationExternalSubject.id)
        .where(
            EvaluationAgent.evaluation_id == evaluation.id,
            EvaluationExternalSubject.kind == EXTERNAL_KIND_IMPORTED_ANSWERS,
            EvaluationExternalSubject.name == name,
        )
        .limit(1)
    )
    if found is not None:
        return found
    subject = EvaluationExternalSubject(evaluation_id=evaluation.id, kind=EXTERNAL_KIND_IMPORTED_ANSWERS, name=name)
    db.add(subject)
    await db.flush()
    db.add(EvaluationAgent(evaluation_id=evaluation.id, external_subject_id=subject.id))
    return subject


def subject_names(job: TrainingJob) -> dict[str, str]:
    name = job.name[:200]
    return {"fine_tuned": f"{name} · fine-tuned", "base": f"{name} · base"}


async def import_held_out(db: AsyncSession, job: TrainingJob, answer_error: str | None = None) -> bool:
    """When the job ends, turn its answers into two scored runs; ``True`` once staged.

    Called for every terminal status: a job that did not complete, or completed
    without answers, is ``unanswered``. Nothing is committed; the caller wakes
    the orchestration once it has.
    """
    if job.evaluation_id is None:
        return False
    answers = job.held_out_answers or {}
    if job.status != "completed" or not all(answers.get(s) for s in SUBJECTS):
        reason = answer_error or (
            "The job did not complete." if job.status != "completed" else "The trainer sent no answers."
        )
        job.held_out_scoring = {"status": "unanswered", "error": reason[:2000]}
        return False
    from app.services.evaluation import dataset_versioning
    from app.services.evaluation.imported_answers import (ImportedAnswer,
                                                          ImportRefusedError,
                                                          import_answers)
    from app.services.evaluation.launch import (LaunchRefusedError,
                                                check_dataset_families,
                                                check_family)

    try:
        evaluation = await db.get(Evaluation, job.evaluation_id)
        if evaluation is None:
            raise HeldOutError("The evaluation was deleted.")
        check_family(evaluation)
        await check_dataset_families(db, evaluation)
        pinned = await dataset_versioning.pin_evaluation_versions(db, evaluation.id)
        positions = await _positions(db, job, pinned)
        names = subject_names(job)
        runs: dict[str, str] = {}
        async with db.begin_nested():
            for subject_key in SUBJECTS:
                rows = [
                    ImportedAnswer(job.dataset_id, positions[entry], item["answer"])
                    for entry, item in answers[subject_key].items()
                    if entry in positions and item["answer"].strip()
                ]
                if not rows:
                    raise HeldOutError("None of the held-out entries is in the evaluation's version of the dataset.")
                subject = await _subject(db, evaluation, names[subject_key])
                label = job.base_model if subject_key == "base" else f"{job.base_model} + {job.name}"
                run = await import_answers(db, evaluation, subject, label=label[:100], answers=rows)
                runs[f"{subject_key}_run_id"] = str(run.id)
    except (HeldOutError, ImportRefusedError, LaunchRefusedError) as refused:
        detail = getattr(refused, "detail", None) or str(refused)
        job.held_out_scoring = {"status": "failed", "error": detail[:2000]}
        return False
    job.held_out_scoring = {"status": "scoring", **runs}
    return True


async def _run_scores(db: AsyncSession, run_id: str) -> tuple[EvaluationRun | None, dict[uuid.UUID, float]]:
    run = await db.get(EvaluationRun, uuid.UUID(run_id))
    if run is None:
        return None, {}
    rows = (
        await db.execute(
            select(EvaluationResult.entry_id, EvaluationResult.score).where(EvaluationResult.run_id == run.id)
        )
    ).all()
    return run, {entry_id: float(score) for entry_id, score in rows if entry_id is not None and score is not None}


async def summary(db: AsyncSession, job: TrainingJob) -> dict[str, Any] | None:
    """What the job page shows of the scoring: its state, both scores, the verdict."""
    if job.evaluation_id is None:
        return None
    state = dict(job.held_out_scoring or {"status": "waiting"})
    if state.get("status") == "waiting" and job.status in ("failed", "cancelled"):
        # Ended where the runner could not report it (offline cancel, silence).
        state = {"status": "unanswered", "error": "The job did not complete."}
    evaluation = await db.get(Evaluation, job.evaluation_id)
    out: dict[str, Any] = {
        "status": state.get("status", "waiting"),
        "error": state.get("error"),
        "evaluation_id": str(job.evaluation_id),
        "evaluation_name": evaluation.name if evaluation else None,
        "entries": len(job.eval_entry_ids or []),
        "answered": {s: len((job.held_out_answers or {}).get(s) or {}) for s in SUBJECTS},
        "cut": {
            s: sum(1 for item in ((job.held_out_answers or {}).get(s) or {}).values() if item.get("cut"))
            for s in SUBJECTS
        },
    }
    if out["status"] != "scoring":
        return out
    tuned_run, tuned = await _run_scores(db, state.get("fine_tuned_run_id", ""))
    base_run, base = await _run_scores(db, state.get("base_run_id", ""))
    if tuned_run is None or base_run is None:
        out.update(status="failed", error="A scored run was deleted from the evaluation.")
        return out
    out["runs"] = {
        "fine_tuned": {"id": str(tuned_run.id), "status": tuned_run.status, "score": tuned_run.score},
        "base": {"id": str(base_run.id), "status": base_run.status, "score": base_run.score},
    }
    if tuned_run.status == "completed" and base_run.status == "completed":
        out["status"] = "scored"
        shared = sorted(set(tuned) & set(base), key=str)
        out["comparison"] = verdict([(tuned[e], base[e]) for e in shared])
    elif "failed" in (tuned_run.status, base_run.status):
        out.update(status="failed", error="The evaluation could not score the answers: see its runs.")
    return out
