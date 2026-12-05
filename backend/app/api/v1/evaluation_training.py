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

"""Fine-tuning API (#3428). Contract: ``dev-docs/training.md``.

Two routers:

* ``router`` (``/api/v1/evaluation-training``), the administrators' Training
  page: jobs (create, start, cancel, duplicate, delete, metrics, data) and the
  trainer on each runner (check, install, roll back, auto-update).
* ``runner_router`` (``/api/v1/runners/training``), runner-authenticated: the
  trainer report, a job's events, a job's training files. A runner reaches
  only the jobs assigned to it.

Both sit behind the evaluation feature flag (``require_evaluation`` in
``main.py``); the runner router also behind ``RUNNERS_ENABLED``.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_runner, require_admin, require_agentic_ai
from app.core.config import settings
from app.core.database import get_db
from app.core.utils import fit_copy_name
from app.models.dataset import Dataset
from app.models.evaluation import EvaluationRun
from app.models.runner import Runner
from app.models.training import TrainingComponent, TrainingJob, TrainingJobMetric
from app.models.user import User
from app.services.audit import log_audit
from app.services.evaluation.training import component as components
from app.services.evaluation.training import held_out, trajectories
from app.services.evaluation.training import jobs as job_service
from app.services.evaluation.training.config import (
    TrainingConfigError,
    check_adapter,
    check_base_model,
    check_method,
    check_scheduler,
    check_target_modules,
    check_target_parameters,
    resolve_hyperparameters,
)
from app.services.evaluation.training.data import (
    DEFAULT_DPO_MAX_SCORE,
    TrainingDataError,
    build_rows,
    freeze_split,
    to_jsonl,
)

router = APIRouter()
runner_router = APIRouter()

_SPLITS = ("train", "eval")


# ── Schemas ─────────────────────────────────────────────────────────────────


class TrainingJobCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    method: str = "sft"
    base_model: str
    adapter: str = "lora"
    lr_scheduler_type: str = "cosine"
    lora_target_modules: list[str] | str | None = None
    lora_target_parameters: list[str] | None = None
    trust_remote_code: bool = False
    hyperparameters: dict[str, Any] = Field(default_factory=dict)
    system_prompt: str | None = Field(default=None, max_length=20000)
    dataset_id: uuid.UUID
    eval_ratio: float = Field(default=0.1, ge=0.0, le=0.5)
    split_seed: int = Field(default=42, ge=0, le=2**31 - 1)
    source_run_id: uuid.UUID | None = None
    dpo_max_score: float | None = Field(default=None, ge=0.0, le=100.0)
    runner_id: uuid.UUID | None = None
    # Score the trained model on the held-out entries in this evaluation (#3873).
    evaluation_id: uuid.UUID | None = None


class TrainingJobUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    base_model: str | None = None
    adapter: str | None = None
    lr_scheduler_type: str | None = None
    lora_target_modules: list[str] | str | None = None
    lora_target_parameters: list[str] | None = None
    trust_remote_code: bool | None = None
    hyperparameters: dict[str, Any] | None = None
    runner_id: uuid.UUID | None = None
    evaluation_id: uuid.UUID | None = None


class ComponentUpdate(BaseModel):
    auto_update: bool


class TrajectorySelection(BaseModel):
    """Which evaluation results become trajectories (``trajectories.collect``)."""

    run_ids: list[uuid.UUID] = Field(min_length=1, max_length=trajectories.MAX_SOURCE_RUNS)
    min_score: float = Field(default=80.0, ge=0.0, le=100.0)
    # The quality metric the minimum is set on; null: the judge's score.
    metric_key: str | None = Field(default=None, max_length=100)
    # Never train on an entry one of these evaluations scores on.
    excluded_evaluation_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)


class TrajectoryDatasetCreate(TrajectorySelection):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    max_entries: int = Field(default=trajectories.MAX_ENTRIES, ge=1, le=trajectories.MAX_ENTRIES)


# ── Helpers ─────────────────────────────────────────────────────────────────


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


async def _job(db: AsyncSession, job_id: uuid.UUID, *, lock: bool = False) -> TrainingJob:
    query = select(TrainingJob).where(TrainingJob.id == job_id)
    if lock:
        query = query.with_for_update()
    job = await db.scalar(query)
    if job is None:
        raise HTTPException(status_code=404, detail="Training job not found")
    return job


async def _serialize(db: AsyncSession, job: TrainingJob) -> dict[str, Any]:
    runner = await db.get(Runner, job.runner_id) if job.runner_id else None
    dataset_name = await db.scalar(select(Dataset.name).where(Dataset.id == job.dataset_id)) if job.dataset_id else None
    return {
        **job_service.serialize_job(job, runner=runner, dataset_name=dataset_name),
        "held_out_scoring": await held_out.summary(db, job),
    }


async def _ask_held_out_scoring(db: AsyncSession, job: TrainingJob, evaluation_id: uuid.UUID | None) -> None:
    """Set the evaluation the job's held-out entries are scored in, or clear it."""
    if evaluation_id is not None and job.trajectory_ids:
        raise _bad_request(
            ValueError(
                "Held-out scoring asks the bare model, without tools: a job of trajectory rows is scored by "
                "serving its adapter to the agent."
            )
        )
    if evaluation_id is not None:
        if not job.eval_entry_ids:
            raise _bad_request(ValueError("The job holds no entry out: raise the held-out share to score it."))
        try:
            await held_out.check_evaluation(db, evaluation_id, job.dataset_id)
        except held_out.HeldOutError as exc:
            raise _bad_request(exc) from exc
    held_out.ask(job, evaluation_id)


async def _runner(db: AsyncSession, runner_id: uuid.UUID) -> Runner:
    runner = await db.get(Runner, runner_id)
    if runner is None or not runner.is_active:
        raise HTTPException(status_code=404, detail="Runner not found")
    return runner


def _require_runners() -> None:
    if not settings.runners_enabled:
        raise HTTPException(status_code=404, detail="Runners are disabled")


# ── Jobs ────────────────────────────────────────────────────────────────────


@router.get("/jobs")
async def list_jobs(user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    jobs = (await db.execute(select(TrainingJob).order_by(TrainingJob.created_at.desc()).limit(500))).scalars().all()
    return [await _serialize(db, job) for job in jobs]


@router.post("/jobs", status_code=status.HTTP_201_CREATED)
async def create_job(body: TrainingJobCreate, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    try:
        method = check_method(body.method)
        base_model = check_base_model(body.base_model)
        adapter = check_adapter(body.adapter)
        scheduler = check_scheduler(body.lr_scheduler_type)
        targets = check_target_modules(body.lora_target_modules)
        target_parameters = check_target_parameters(body.lora_target_parameters)
        hyperparameters = resolve_hyperparameters(body.hyperparameters)
    except TrainingConfigError as exc:
        raise _bad_request(exc) from exc
    dataset = await db.scalar(select(Dataset).where(Dataset.id == body.dataset_id).with_for_update())
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    if method == "dpo":
        if body.source_run_id is None:
            raise _bad_request(ValueError("A DPO job needs the evaluation run whose answers are rejected."))
        run = await db.get(EvaluationRun, body.source_run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Evaluation run not found")
    if body.runner_id is not None:
        await _runner(db, body.runner_id)
    try:
        split = await freeze_split(db, dataset, body.eval_ratio, body.split_seed, method)
    except TrainingDataError as exc:
        raise _bad_request(exc) from exc
    job = TrainingJob(
        user_id=user.id,
        name=body.name.strip(),
        description=body.description,
        status="draft",
        method=method,
        base_model=base_model,
        adapter=adapter,
        lr_scheduler_type=scheduler,
        lora_target_modules=targets,
        lora_target_parameters=target_parameters,
        trust_remote_code=body.trust_remote_code,
        hyperparameters=hyperparameters,
        system_prompt=body.system_prompt,
        dataset_id=dataset.id,
        dataset_version=split.dataset_version,
        dataset_family=dataset.family,
        source_run_id=body.source_run_id,
        dpo_max_score=(body.dpo_max_score if body.dpo_max_score is not None else DEFAULT_DPO_MAX_SCORE)
        if method == "dpo"
        else None,
        eval_ratio=body.eval_ratio,
        split_seed=body.split_seed,
        train_entry_ids=split.train,
        eval_entry_ids=split.eval,
        trajectory_ids=split.trajectories or None,
        runner_id=body.runner_id,
    )
    db.add(job)
    await db.flush()
    try:
        job.train_rows = len(await build_rows(db, job, "train"))
        job.eval_rows = len(await build_rows(db, job, "eval"))
    except TrainingDataError as exc:
        raise _bad_request(exc) from exc
    if body.evaluation_id is not None:
        await _ask_held_out_scoring(db, job, body.evaluation_id)
    if job.train_rows == 0:
        raise _bad_request(
            ValueError(
                "No training row: the run has no answer at or below the score ceiling."
                if method == "dpo"
                else "No training row."
            )
        )
    await log_audit(
        db,
        user=user,
        action="create",
        entity_type="training_job",
        entity_id=str(job.id),
        entity_name=job.name,
        summary=f"Created training job '{job.name}' ({method}, {base_model})",
    )
    await db.commit()
    await db.refresh(job)
    return await _serialize(db, job)


@router.get("/jobs/{job_id}")
async def get_job(job_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    job = await _job(db, job_id)
    await job_service.reconcile(db, job)
    await db.commit()
    await db.refresh(job)
    return await _serialize(db, job)


@router.patch("/jobs/{job_id}")
async def update_job(
    job_id: uuid.UUID, body: TrainingJobUpdate, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    job = await _job(db, job_id, lock=True)
    fields = body.model_fields_set
    if fields - {"name", "description"} and job.status != "draft":
        raise HTTPException(status_code=409, detail="Only a draft job's training settings can change.")
    try:
        if "name" in fields and body.name:
            job.name = body.name.strip()
        if "description" in fields:
            job.description = body.description
        if "base_model" in fields and body.base_model is not None:
            job.base_model = check_base_model(body.base_model)
        if "adapter" in fields and body.adapter is not None:
            job.adapter = check_adapter(body.adapter)
        if "lr_scheduler_type" in fields and body.lr_scheduler_type is not None:
            job.lr_scheduler_type = check_scheduler(body.lr_scheduler_type)
        if "lora_target_modules" in fields:
            job.lora_target_modules = check_target_modules(body.lora_target_modules)
        if "lora_target_parameters" in fields:
            job.lora_target_parameters = check_target_parameters(body.lora_target_parameters)
        if "trust_remote_code" in fields and body.trust_remote_code is not None:
            job.trust_remote_code = body.trust_remote_code
        if "hyperparameters" in fields:
            job.hyperparameters = resolve_hyperparameters({**(job.hyperparameters or {}), **(body.hyperparameters or {})})
    except TrainingConfigError as exc:
        raise _bad_request(exc) from exc
    if "runner_id" in fields:
        if body.runner_id is not None:
            await _runner(db, body.runner_id)
        job.runner_id = body.runner_id
    if "evaluation_id" in fields:
        await _ask_held_out_scoring(db, job, body.evaluation_id)
    await log_audit(
        db, user=user, action="update", entity_type="training_job", entity_id=str(job.id),
        entity_name=job.name, summary=f"Updated training job '{job.name}'",
    )
    await db.commit()
    await db.refresh(job)
    return await _serialize(db, job)


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(job_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    job = await _job(db, job_id, lock=True)
    if job.status in ("queued", "running"):
        raise HTTPException(status_code=409, detail="Cancel the job before deleting it.")
    await log_audit(
        db, user=user, action="delete", entity_type="training_job", entity_id=str(job.id),
        entity_name=job.name, summary=f"Deleted training job '{job.name}'",
    )
    await db.delete(job)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/jobs/{job_id}/start")
async def start_job(job_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    _require_runners()
    job = await _job(db, job_id, lock=True)
    try:
        await job_service.start_job(db, job, user.id)
    except job_service.TrainingJobError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await log_audit(
        db, user=user, action="trigger", entity_type="training_job", entity_id=str(job.id),
        entity_name=job.name, summary=f"Started training job '{job.name}'",
        details={"runner_id": str(job.runner_id), "trainer_version": job.trainer_version},
    )
    await db.commit()
    await db.refresh(job)
    return await _serialize(db, job)


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    job = await _job(db, job_id, lock=True)
    try:
        await job_service.cancel_job(db, job, user.id)
    except job_service.TrainingJobError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await log_audit(
        db, user=user, action="cancel", entity_type="training_job", entity_id=str(job.id),
        entity_name=job.name, summary=f"Cancelled training job '{job.name}'",
    )
    await db.commit()
    await db.refresh(job)
    return await _serialize(db, job)


@router.post("/jobs/{job_id}/duplicate", status_code=status.HTTP_201_CREATED)
async def duplicate_job(job_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    """A new draft with the same settings and the same frozen split."""
    source = await _job(db, job_id)
    copy = TrainingJob(
        user_id=user.id,
        name=fit_copy_name(source.name, TrainingJob.__table__.c.name, suffix=" (copy)"),
        description=source.description,
        status="draft",
        **{
            field: getattr(source, field)
            for field in (
                "method", "base_model", "adapter", "lr_scheduler_type", "lora_target_modules",
                "lora_target_parameters", "trust_remote_code",
                "hyperparameters", "system_prompt", "dataset_id", "dataset_version", "dataset_family",
                "source_run_id", "dpo_max_score", "eval_ratio", "split_seed", "train_entry_ids",
                "eval_entry_ids", "trajectory_ids", "train_rows", "eval_rows", "runner_id",
            )
        },
    )
    held_out.ask(copy, source.evaluation_id)
    db.add(copy)
    await db.flush()
    await log_audit(
        db, user=user, action="create", entity_type="training_job", entity_id=str(copy.id),
        entity_name=copy.name, summary=f"Duplicated training job '{source.name}'",
    )
    await db.commit()
    await db.refresh(copy)
    return await _serialize(db, copy)


@router.get("/evaluations")
async def evaluations_for_dataset(
    dataset_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """The evaluations a job on this dataset can be scored in: those that score the dataset."""
    return [
        {"id": str(e.id), "name": e.name, "family": e.family}
        for e in await held_out.evaluations_for_dataset(db, dataset_id)
    ]


# ── Datasets of trajectories ────────────────────────────────────────────────


async def _select_trajectories(db: AsyncSession, body: TrajectorySelection, max_entries: int) -> trajectories.Selection:
    try:
        return await trajectories.collect(
            db,
            run_ids=body.run_ids,
            min_score=body.min_score,
            metric_key=body.metric_key,
            excluded_evaluation_ids=body.excluded_evaluation_ids,
            max_entries=max_entries,
        )
    except trajectories.TrajectoryBuildError as exc:
        raise _bad_request(exc) from exc


@router.post("/trajectories/preview")
async def preview_trajectories(
    body: TrajectorySelection, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """What a dataset built from these runs would hold, and why each other result is left out."""
    return trajectories.preview(await _select_trajectories(db, body, trajectories.MAX_ENTRIES))


@router.post("/trajectories/datasets", status_code=status.HTTP_201_CREATED)
async def create_trajectory_dataset(
    body: TrajectoryDatasetCreate, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    """A new dataset whose entries hold the agent runs these evaluation runs scored well."""
    selection = await _select_trajectories(db, body, body.max_entries)
    try:
        dataset = await trajectories.build_dataset(
            db,
            selection,
            name=body.name,
            description=body.description,
            user_id=user.id,
            metric_key=trajectories.check_metric(body.metric_key),
        )
    except trajectories.TrajectoryBuildError as exc:
        raise _bad_request(exc) from exc
    kept = len(selection.kept)
    await log_audit(
        db,
        user=user,
        action="create",
        entity_type="dataset",
        entity_id=str(dataset.id),
        entity_name=dataset.name,
        summary=f"Built dataset '{dataset.name}' from {kept} agent trajectories",
        details={
            "run_ids": [str(i) for i in body.run_ids],
            "min_score": body.min_score,
            "metric_key": body.metric_key,
            "excluded_evaluation_ids": [str(i) for i in body.excluded_evaluation_ids],
        },
    )
    await db.commit()
    return {"dataset_id": str(dataset.id), "name": dataset.name, "trajectories": kept, "skipped": selection.skipped}


@router.get("/datasets/{dataset_id}/trajectories")
async def dataset_trajectories(
    dataset_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """How many of a dataset's entries hold a trajectory: what kind of rows a job on it trains on."""
    if await db.scalar(select(Dataset.id).where(Dataset.id == dataset_id)) is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    return await trajectories.dataset_trajectory_summary(db, dataset_id)


@router.get("/jobs/{job_id}/metrics")
async def job_metrics(
    job_id: uuid.UUID,
    after_id: int = Query(0, ge=0),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    await _job(db, job_id)
    rows = (
        await db.execute(
            select(TrainingJobMetric)
            .where(TrainingJobMetric.job_id == job_id, TrainingJobMetric.id > after_id)
            .order_by(TrainingJobMetric.id)
            .limit(job_service.MAX_METRIC_ROWS)
        )
    ).scalars().all()
    return [job_service.serialize_metric(row) for row in rows]


@router.get("/jobs/{job_id}/data/{split}")
async def job_data(job_id: uuid.UUID, split: str, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """The JSONL a split trains on, as the runner downloads it."""
    if split not in _SPLITS:
        raise HTTPException(status_code=404, detail="Unknown split")
    job = await _job(db, job_id)
    rows = await build_rows(db, job, split)
    filename = f"{job.name[:60].replace('/', '_')}-{split}.jsonl"
    return Response(
        content=to_jsonl(rows),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Trainer on the runners ──────────────────────────────────────────────────


@router.get("/release")
async def trainer_release(user: User = Depends(require_admin)):
    return components.expected_release().as_dict()


@router.get("/runners")
async def list_trainer_runners(user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """Every active runner, each with the trainer it reported (or none yet)."""
    rows = (
        await db.execute(
            select(Runner, TrainingComponent)
            .outerjoin(TrainingComponent, TrainingComponent.runner_id == Runner.id)
            .where(Runner.is_active.is_(True))
            .order_by(Runner.name)
        )
    ).all()
    return [
        {**components.serialize_component(component, runner), "has_training_capability": _has_capability(runner)}
        for runner, component in rows
    ]


def _has_capability(runner: Runner) -> bool:
    from app.models.runner import PERMISSION_MODE_FULL_CONTROL

    return runner.permission_mode == PERMISSION_MODE_FULL_CONTROL or components.TRAINING_KIND in (
        runner.capabilities or []
    )


async def _runner_action(db: AsyncSession, runner_id: uuid.UUID, user: User, action: str) -> dict[str, Any]:
    _require_runners()
    runner = await _runner(db, runner_id)
    try:
        if action == "inspect":
            command_id = await components.request_inspect(runner, user.id)
        elif action == "install":
            command_id = await components.request_install(db, runner, user.id)
        else:
            command_id = await components.request_rollback(db, runner, user.id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await log_audit(
        db, user=user, action="configure", entity_type="training_component", entity_id=str(runner.id),
        entity_name=runner.name, summary=f"Trainer {action} sent to runner '{runner.name}'",
        details={"expected": components.expected_release().as_dict()}
        if action == "install"
        else {"auto_update": False}
        if action == "rollback"
        else None,
    )
    await db.commit()
    return {"command_id": command_id}


@router.post("/runners/{runner_id}/inspect")
async def inspect_trainer(runner_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return await _runner_action(db, runner_id, user, "inspect")


@router.post("/runners/{runner_id}/install")
async def install_trainer(runner_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    return await _runner_action(db, runner_id, user, "install")


@router.post("/runners/{runner_id}/rollback")
async def rollback_trainer(runner_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return await _runner_action(db, runner_id, user, "rollback")


@router.patch("/runners/{runner_id}")
async def update_trainer_settings(
    runner_id: uuid.UUID, body: ComponentUpdate, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    runner = await _runner(db, runner_id)
    component = await components.get_or_create_component(db, runner.id)
    component.auto_update = body.auto_update
    await log_audit(
        db, user=user, action="configure", entity_type="training_component", entity_id=str(runner.id),
        entity_name=runner.name,
        summary=f"Trainer auto-update {'on' if body.auto_update else 'off'} for runner '{runner.name}'",
    )
    await db.commit()
    return components.serialize_component(component, runner)


# ── Runner-facing ───────────────────────────────────────────────────────────


async def _runner_job(db: AsyncSession, runner: Runner, job_id: uuid.UUID, *, lock: bool = False) -> TrainingJob:
    job = await _job(db, job_id, lock=lock)
    if job.runner_id != runner.id:
        # Not this runner's: indistinguishable from a job that does not exist.
        raise HTTPException(status_code=404, detail="Training job not found")
    return job


@runner_router.post("/component")
async def report_component(body: dict, runner: Runner = Depends(get_current_runner), db: AsyncSession = Depends(get_db)):
    _require_runners()
    await components.record_report(db, runner, body)
    await db.commit()
    return {"ok": True}


@runner_router.post("/jobs/{job_id}/events")
async def report_job_events(
    job_id: uuid.UUID, body: dict, runner: Runner = Depends(get_current_runner), db: AsyncSession = Depends(get_db)
):
    _require_runners()
    job = await _runner_job(db, runner, job_id, lock=True)
    staged = await job_service.ingest_report(db, job, body)
    await db.commit()
    if staged:
        from app.services.orchestration_engine import notify_orchestration_wake

        # The held-out answers' scoring is staged: start it now, not at the next sweep.
        await notify_orchestration_wake()
    return {"ok": True, "status": job.status}


@runner_router.get("/jobs/{job_id}/data/{split}")
async def runner_job_data(
    job_id: uuid.UUID, split: str, runner: Runner = Depends(get_current_runner), db: AsyncSession = Depends(get_db)
):
    _require_runners()
    if split not in _SPLITS:
        raise HTTPException(status_code=404, detail="Unknown split")
    job = await _runner_job(db, runner, job_id)
    if job.status not in ("queued", "running"):
        raise HTTPException(status_code=409, detail="The job is not starting")
    if split == "eval" and not job.eval_entry_ids:
        raise HTTPException(status_code=404, detail="No held-out split")
    rows = await build_rows(db, job, split)
    if not rows:
        raise HTTPException(status_code=404, detail="No rows in this split")
    return Response(content=to_jsonl(rows), media_type="application/x-ndjson")
