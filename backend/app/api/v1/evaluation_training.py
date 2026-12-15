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

from app.api.deps import (get_current_runner, require_admin,
                          require_agentic_ai, require_ai_enabled)
from app.api.v1.helpers import (ENTITY_LIST_SCOPE_DESCRIPTION, EntityListScope,
                                apply_group_share_fields,
                                apply_user_share_fields, can_manage,
                                get_user_group_ids,
                                handle_company_managed_toggle,
                                list_scope_admin_bypass, user_visible_query,
                                wants_access_restriction)
from app.core.config import settings
from app.core.database import get_db
from app.models.dataset import Dataset
from app.models.runner import Runner
from app.models.training import (TrainingComponent, TrainingJob,
                                 TrainingJobMetric)
from app.models.user import User
from app.services.audit import log_audit
from app.services.evaluation.ownership import (
    OwnerTransferRequest, OwnerTransferResponse,
    transfer_evaluation_module_entity, transfer_response)
from app.services.evaluation.training import component as components
from app.services.evaluation.training import held_out
from app.services.evaluation.training import jobs as job_service
from app.services.evaluation.training import plan as training_plan
from app.services.evaluation.training import trajectories
from app.services.evaluation.training.config import (TrainingConfigError,
                                                     check_adapter,
                                                     check_base_model,
                                                     check_scheduler,
                                                     check_target_modules,
                                                     check_target_parameters,
                                                     resolve_hyperparameters)
from app.services.evaluation.training.data import build_rows, to_jsonl
from fastapi import (APIRouter, Depends, HTTPException, Query, Request,
                     Response, status)
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
    # The plan (dev-docs/training.md > Planning board).
    objective: str | None = Field(default=None, max_length=5000)
    priority: str | None = None
    planned_start_at: str | None = None
    acceptance_verdict: str | None = None


class TrainingJobDeliver(BaseModel):
    note: str | None = Field(default=None, max_length=5000)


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
    objective: str | None = Field(default=None, max_length=5000)
    priority: str | None = None
    planned_start_at: str | None = None
    acceptance_verdict: str | None = None
    # Sharing (``dev-docs/training.md`` > Access): an omitted field is kept.
    is_company_managed: bool | None = None
    shared_group_ids: list[str] | None = None
    shared_group_permissions: dict[str, str] | None = None
    shared_user_ids: list[str] | None = None
    shared_user_permissions: dict[str, str] | None = None
    access_restricted: bool | None = None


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


def _service_error(exc: Exception) -> HTTPException:
    """The HTTP answer of a jobs-service refusal."""
    if isinstance(exc, job_service.TrainingNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, job_service.TrainingJobError):
        return HTTPException(status_code=409, detail=str(exc))
    return _bad_request(exc)


async def _job(db: AsyncSession, job_id: uuid.UUID, *, lock: bool = False) -> TrainingJob:
    query = select(TrainingJob).where(TrainingJob.id == job_id)
    if lock:
        query = query.with_for_update()
    job = await db.scalar(query)
    if job is None:
        raise HTTPException(status_code=404, detail="Training job not found")
    return job


async def _serialize(db: AsyncSession, job: TrainingJob, user: User) -> dict[str, Any]:
    runner = await db.get(Runner, job.runner_id) if job.runner_id else None
    dataset_name = await db.scalar(select(Dataset.name).where(Dataset.id == job.dataset_id)) if job.dataset_id else None
    owner = await db.get(User, job.user_id) if job.user_id else None
    managed = can_manage(user, job)
    return {
        **job_service.serialize_job(job, runner=runner, dataset_name=dataset_name),
        "owner_name": (owner.full_name or owner.email) if owner else None,
        "can_manage": managed,
        # The transfer route takes whoever manages the job: administrators, as the module.
        "can_transfer": managed,
        "held_out_scoring": await held_out.summary(db, job),
    }


async def _runner(db: AsyncSession, runner_id: uuid.UUID) -> Runner:
    try:
        return await job_service.active_runner(db, runner_id)
    except job_service.TrainingNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _require_runners() -> None:
    if not settings.runners_enabled:
        raise HTTPException(status_code=404, detail="Runners are disabled")


# ── Jobs ────────────────────────────────────────────────────────────────────


@router.get("/jobs")
async def list_jobs(
    scope: EntityListScope = Query("visible", description=ENTITY_LIST_SCOPE_DESCRIPTION),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """The caller's own jobs, those shared with them and the company-managed ones; ``scope=all`` every job."""
    user_group_ids = await get_user_group_ids(db, user.id)
    query = user_visible_query(TrainingJob, user.id, user_group_ids, is_admin=list_scope_admin_bypass(scope, user))
    jobs = (await db.execute(query.order_by(TrainingJob.created_at.desc()).limit(500))).scalars().all()
    return [await _serialize(db, job, user) for job in jobs]


@router.get("/plan")
async def get_plan(
    stage: list[str] | None = Query(default=None),
    runner_id: uuid.UUID | None = None,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """The planning board: every job as a self-contained plan item, with the plan's vocabularies."""
    return {
        **training_plan.vocabularies(),
        "items": await training_plan.load_plan(db, stages=stage, runner_id=runner_id),
    }


@router.post("/jobs", status_code=status.HTTP_201_CREATED)
async def create_job(
    body: TrainingJobCreate,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    try:
        job = await job_service.create_job(db, user.id, body.model_dump(exclude_unset=False))
    except (job_service.TrainingJobInvalidError, job_service.TrainingNotFoundError) as exc:
        raise _service_error(exc) from exc
    await log_audit(
        db,
        user=user,
        action="create",
        entity_type="training_job",
        entity_id=str(job.id),
        entity_name=job.name,
        summary=f"Created training job '{job.name}' ({job.method}, {job.base_model})",
    )
    await db.commit()
    await db.refresh(job)
    await training_plan.publish(training_plan.EVENT_PLANNED, job)
    return await _serialize(db, job, user)


@router.get("/jobs/{job_id}")
async def get_job(job_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    job = await _job(db, job_id)
    previous = job.status
    await job_service.reconcile(db, job)
    await db.commit()
    await db.refresh(job)
    await training_plan.announce_status(job, previous)
    return await _serialize(db, job, user)


@router.get("/jobs/{job_id}/plan")
async def get_job_plan_item(job_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """One job as a self-contained plan item (what ``get_training_job`` serves an agent)."""
    return await training_plan.plan_item(db, await _job(db, job_id))


@router.patch("/jobs/{job_id}")
async def update_job(
    job_id: uuid.UUID, body: TrainingJobUpdate, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    job = await _job(db, job_id, lock=True)
    fields = body.model_fields_set
    if fields & job_service.DRAFT_ONLY_FIELDS and job.status != "draft":
        raise HTTPException(status_code=409, detail="Only a draft job's training settings can change.")
    if fields & job_service.PLAN_FIELDS and job.delivered_at is not None:
        raise HTTPException(status_code=409, detail="A delivered job's plan no longer changes.")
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
            job.hyperparameters = resolve_hyperparameters(
                {**(job.hyperparameters or {}), **(body.hyperparameters or {})}
            )
    except TrainingConfigError as exc:
        raise _bad_request(exc) from exc
    if "runner_id" in fields:
        if body.runner_id is not None:
            await _runner(db, body.runner_id)
        job.runner_id = body.runner_id
    try:
        if "evaluation_id" in fields:
            await job_service.set_held_out_scoring(db, job, body.evaluation_id)
        job_service.apply_plan(job, {k: getattr(body, k) for k in fields & job_service.PLAN_FIELDS})
    except job_service.TrainingJobInvalidError as exc:
        raise _bad_request(exc) from exc
    # Sharing: groups, then the company-managed toggle (no agent binds a job),
    # then the per-user grants, which read it (``access_restricted``).
    await apply_group_share_fields(db, job, body, partial=True)
    await handle_company_managed_toggle(
        db,
        user,
        job,
        body.is_company_managed,
        agent_field=None,
        keep_grants=wants_access_restriction(body, job),
    )
    await apply_user_share_fields(db, job, body, partial=True)
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="training_job",
        entity_id=str(job.id),
        entity_name=job.name,
        summary=f"Updated training job '{job.name}'",
    )
    await db.commit()
    await db.refresh(job)
    return await _serialize(db, job, user)


@router.post("/jobs/{job_id}/transfer", response_model=OwnerTransferResponse)
async def transfer_job(
    job_id: uuid.UUID,
    body: OwnerTransferRequest,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
):
    """Give a job to another active administrator (``services/evaluation/ownership.py``), whatever its status.

    Behind the AI gate, as the evaluation and dataset transfers."""
    job = await _job(db, job_id, lock=True)
    transferred = await transfer_evaluation_module_entity(
        db,
        actor=user,
        entity=job,
        entity_type="training_job",
        new_owner_id=body.user_id,
        keep_access=body.keep_access,
        request=request,
    )
    await db.commit()
    return await transfer_response(db, job, transferred=transferred, keep_access=body.keep_access)


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(job_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    job = await _job(db, job_id, lock=True)
    if job.status in ("queued", "running"):
        raise HTTPException(status_code=409, detail="Cancel the job before deleting it.")
    await log_audit(
        db,
        user=user,
        action="delete",
        entity_type="training_job",
        entity_id=str(job.id),
        entity_name=job.name,
        summary=f"Deleted training job '{job.name}'",
    )
    await db.delete(job)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/jobs/{job_id}/start")
async def start_job(
    job_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    _require_runners()
    job = await _job(db, job_id, lock=True)
    previous = job.status
    try:
        await job_service.start_job(db, job, user.id)
    except job_service.TrainingJobError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await log_audit(
        db,
        user=user,
        action="trigger",
        entity_type="training_job",
        entity_id=str(job.id),
        entity_name=job.name,
        summary=f"Started training job '{job.name}'",
        details={"runner_id": str(job.runner_id), "trainer_version": job.trainer_version},
    )
    await db.commit()
    await db.refresh(job)
    await training_plan.announce_status(job, previous)
    return await _serialize(db, job, user)


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    job = await _job(db, job_id, lock=True)
    previous = job.status
    try:
        await job_service.cancel_job(db, job, user.id)
    except job_service.TrainingJobError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await log_audit(
        db,
        user=user,
        action="cancel",
        entity_type="training_job",
        entity_id=str(job.id),
        entity_name=job.name,
        summary=f"Cancelled training job '{job.name}'",
    )
    await db.commit()
    await db.refresh(job)
    await training_plan.announce_status(job, previous)
    return await _serialize(db, job, user)


@router.post("/jobs/{job_id}/deliver")
async def deliver_job(
    job_id: uuid.UUID,
    body: TrainingJobDeliver,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Mark a completed job delivered: its adapter handed over, with a note (where it is served, what was decided)."""
    job = await _job(db, job_id, lock=True)
    try:
        job_service.deliver_job(job, body.note)
    except (job_service.TrainingJobError, job_service.TrainingJobInvalidError) as exc:
        raise _service_error(exc) from exc
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="training_job",
        entity_id=str(job.id),
        entity_name=job.name,
        summary=f"Delivered training job '{job.name}'",
    )
    await db.commit()
    await db.refresh(job)
    await training_plan.publish(training_plan.EVENT_DELIVERED, job)
    return await _serialize(db, job, user)


@router.post("/jobs/{job_id}/duplicate", status_code=status.HTTP_201_CREATED)
async def duplicate_job(
    job_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    """A new draft with the same settings, the same frozen split and the same plan (not its delivery)."""
    source = await _job(db, job_id)
    copy = job_service.duplicate_job(source, user.id)
    db.add(copy)
    await db.flush()
    await log_audit(
        db,
        user=user,
        action="create",
        entity_type="training_job",
        entity_id=str(copy.id),
        entity_name=copy.name,
        summary=f"Duplicated training job '{source.name}'",
    )
    await db.commit()
    await db.refresh(copy)
    await training_plan.publish(training_plan.EVENT_PLANNED, copy)
    return await _serialize(db, copy, user)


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
    body: TrajectoryDatasetCreate,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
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
        (
            await db.execute(
                select(TrainingJobMetric)
                .where(TrainingJobMetric.job_id == job_id, TrainingJobMetric.id > after_id)
                .order_by(TrainingJobMetric.id)
                .limit(job_service.MAX_METRIC_ROWS)
            )
        )
        .scalars()
        .all()
    )
    return [job_service.serialize_metric(row) for row in rows]


@router.get("/jobs/{job_id}/data/{split}")
async def job_data(
    job_id: uuid.UUID, split: str, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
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
        db,
        user=user,
        action="configure",
        entity_type="training_component",
        entity_id=str(runner.id),
        entity_name=runner.name,
        summary=f"Trainer {action} sent to runner '{runner.name}'",
        details={"expected": components.expected_release().as_dict()}
        if action == "install"
        else {"auto_update": False}
        if action == "rollback"
        else None,
    )
    await db.commit()
    return {"command_id": command_id}


@router.post("/runners/{runner_id}/inspect")
async def inspect_trainer(
    runner_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    return await _runner_action(db, runner_id, user, "inspect")


@router.post("/runners/{runner_id}/install")
async def install_trainer(
    runner_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    return await _runner_action(db, runner_id, user, "install")


@router.post("/runners/{runner_id}/rollback")
async def rollback_trainer(
    runner_id: uuid.UUID, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    return await _runner_action(db, runner_id, user, "rollback")


@router.patch("/runners/{runner_id}")
async def update_trainer_settings(
    runner_id: uuid.UUID, body: ComponentUpdate, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    runner = await _runner(db, runner_id)
    component = await components.get_or_create_component(db, runner.id)
    component.auto_update = body.auto_update
    await log_audit(
        db,
        user=user,
        action="configure",
        entity_type="training_component",
        entity_id=str(runner.id),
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
async def report_component(
    body: dict, runner: Runner = Depends(get_current_runner), db: AsyncSession = Depends(get_db)
):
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
    previous = job.status
    staged = await job_service.ingest_report(db, job, body)
    await db.commit()
    await training_plan.announce_status(job, previous)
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
