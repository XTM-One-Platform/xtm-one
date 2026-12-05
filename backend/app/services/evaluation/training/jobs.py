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

"""Training jobs: create, start, cancel, ingest what the runner relays, sweep.

Lifecycle (``dev-docs/training.md`` > Lifecycle): ``draft`` -> ``queued`` (the
``start`` command is sent) -> ``running`` (the runner says the container
started) -> ``completed`` / ``failed`` / ``cancelled``. The runner reports the
end; the scheduler fails a queued job whose start command failed and a running
job the runner stopped reporting on.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.runner import Runner, RunnerCommand
from app.models.training import (
    TRAINING_ACTIVE_STATUSES,
    TRAINING_TERMINAL_STATUSES,
    TrainingComponent,
    TrainingJob,
    TrainingJobMetric,
)
from app.services.evaluation.training import held_out
from app.services.evaluation.training.component import can_start_jobs, dispatch
from app.services.evaluation.training.config import trainer_config
from app.services.evaluation.training.data import rows_kind
from app.services.runners import is_runner_online

logger = logging.getLogger(__name__)

#: Most log lines a job keeps (the page's live tail; the failure's last lines).
LOG_TAIL_LINES = 300
#: Most events and log lines one report may carry.
MAX_EVENTS_PER_REPORT = 1000
MAX_LOG_LINES_PER_REPORT = 1000
#: Most metric rows the page reads for one job.
MAX_METRIC_ROWS = 50_000

_METRIC_KINDS = {"train", "eval", "summary"}
# What the artifact event says about the adapter, kept on the job: where it is,
# its size and base model, and what it trains (``moe_lora_3d``: LoRA on fused
# MoE expert weights, served with vLLM's 3D MoE LoRA format).
_ARTIFACT_FIELDS = (
    "kind", "path", "size_bytes", "base_model",
    "lora_target_modules", "lora_target_parameters", "moe_lora_3d",
)
_PROGRESS_FIELDS = (
    "step",
    "total_steps",
    "epoch",
    "percentage",
    "elapsed_s",
    "remaining_s",
    "throughput_tokens_s",
    "total_tokens",
)


class TrainingJobError(ValueError):
    """An action the job's state refuses; the message says why."""


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def serialize_job(job: TrainingJob, *, runner: Runner | None = None, dataset_name: str | None = None) -> dict[str, Any]:
    return {
        "id": str(job.id),
        "name": job.name,
        "description": job.description,
        "status": job.status,
        "method": job.method,
        "base_model": job.base_model,
        "adapter": job.adapter,
        "lr_scheduler_type": job.lr_scheduler_type,
        "lora_target_modules": job.lora_target_modules or "all-linear",
        "lora_target_parameters": job.lora_target_parameters or None,
        "trust_remote_code": bool(job.trust_remote_code),
        "hyperparameters": job.hyperparameters or {},
        "system_prompt": job.system_prompt,
        "dataset_id": str(job.dataset_id) if job.dataset_id else None,
        "dataset_name": dataset_name,
        "dataset_version": job.dataset_version,
        "dataset_family": job.dataset_family,
        "source_run_id": str(job.source_run_id) if job.source_run_id else None,
        "dpo_max_score": job.dpo_max_score,
        "eval_ratio": job.eval_ratio,
        "split_seed": job.split_seed,
        "train_rows": job.train_rows,
        "eval_rows": job.eval_rows,
        "eval_entry_ids": job.eval_entry_ids or [],
        "rows_kind": rows_kind(job),
        "trajectory_rows": len(job.trajectory_ids or {}),
        "runner_id": str(job.runner_id) if job.runner_id else None,
        "runner_name": runner.name if runner else None,
        "runner_online": is_runner_online(runner) if runner else False,
        "trainer_version": job.trainer_version,
        "phase": job.phase,
        "progress": job.progress or {},
        "latest_gpus": job.latest_gpus or [],
        "log_tail": job.log_tail or [],
        "artifact": job.artifact,
        "error": job.error,
        "exit_code": job.exit_code,
        "cancel_requested_at": _iso(job.cancel_requested_at),
        "started_at": _iso(job.started_at),
        "finished_at": _iso(job.finished_at),
        "last_event_at": _iso(job.last_event_at),
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
    }


def serialize_metric(row: TrainingJobMetric) -> dict[str, Any]:
    return {"id": row.id, "kind": row.kind, "step": row.step, "data": row.data, "created_at": _iso(row.created_at)}


async def active_job_on_runner(db: AsyncSession, runner_id: uuid.UUID) -> TrainingJob | None:
    return await db.scalar(
        select(TrainingJob)
        .where(TrainingJob.runner_id == runner_id, TrainingJob.status.in_(TRAINING_ACTIVE_STATUSES))
        .limit(1)
    )


async def start_job(db: AsyncSession, job: TrainingJob, user_id: Any) -> None:
    """Send the job to its runner.

    The job is committed as queued *before* the command can be delivered: a
    connected runner gets it at once and downloads the job's data, which a job
    still a draft for other sessions refuses. A command that cannot be sent puts
    the job back to draft. The caller commits what it adds (the audit entry).
    """
    if job.status != "draft":
        raise TrainingJobError("Only a draft job can be started; duplicate it to train again.")
    if job.train_rows <= 0:
        raise TrainingJobError("The job has no training rows.")
    runner = await db.get(Runner, job.runner_id) if job.runner_id else None
    if runner is None:
        raise TrainingJobError("Choose the runner the job trains on.")
    if not is_runner_online(runner):
        raise TrainingJobError(f"The runner {runner.name} is offline.")
    component = await db.get(TrainingComponent, runner.id)
    refusal = can_start_jobs(component)
    if refusal:
        raise TrainingJobError(refusal)
    other = await active_job_on_runner(db, runner.id)
    if other is not None:
        raise TrainingJobError(f"The runner is already training '{other.name}'; one job runs at a time.")
    job.status = "queued"
    job.trainer_version = component.installed_version if component else None
    job.phase = None
    job.error = None
    job.progress = {}
    job.started_at = _now()
    job.last_event_at = _now()
    await db.commit()
    try:
        command_id = await dispatch(
            runner, {"action": "start", "job_id": str(job.id), "config": trainer_config(job)}, user_id
        )
    except (PermissionError, RuntimeError) as exc:
        job.status = "draft"
        job.started_at = None
        job.last_event_at = None
        await db.commit()
        raise TrainingJobError(str(exc)) from exc
    job.start_command_id = uuid.UUID(command_id)


async def cancel_job(db: AsyncSession, job: TrainingJob, user_id: Any) -> None:
    """Stop a queued or running job. The caller commits."""
    if job.status not in TRAINING_ACTIVE_STATUSES:
        raise TrainingJobError("Only a queued or running job can be cancelled.")
    job.cancel_requested_at = _now()
    runner = await db.get(Runner, job.runner_id) if job.runner_id else None
    if runner is not None and is_runner_online(runner):
        try:
            await dispatch(runner, {"action": "cancel", "job_id": str(job.id)}, user_id)
            return
        except (PermissionError, RuntimeError) as exc:
            logger.info("Training cancel not delivered to runner %s: %s", runner.id, exc)
    # Nobody to tell: the job ends here; a runner coming back with it is
    # told nothing more, and its late reports are ignored.
    _finish(job, "cancelled", "Cancelled while the runner was offline.")


def _finish(job: TrainingJob, status: str, error: str | None = None) -> None:
    job.status = status
    job.finished_at = _now()
    if error and not job.error:
        job.error = error[:4000]


def _progress_from(event: dict[str, Any]) -> dict[str, Any]:
    progress = {k: event.get(k) for k in _PROGRESS_FIELDS if event.get(k) is not None}
    raw = event.get("values")
    values: dict[str, Any] = raw if isinstance(raw, dict) else {}
    for key in ("loss", "lr", "grad_norm"):
        if values.get(key) is not None:
            progress[key] = values[key]
    return progress


def _apply_event(db: AsyncSession, job: TrainingJob, event: dict[str, Any], now: datetime) -> None:
    kind = event.get("type")
    if kind == "started":
        if isinstance(event.get("version"), str):
            job.trainer_version = event["version"][:128]
        if job.status == "queued":
            job.status = "running"
    elif kind == "phase":
        if isinstance(event.get("phase"), str):
            job.phase = event["phase"][:40]
        if isinstance(event.get("total_steps"), int):
            job.progress = {**(job.progress or {}), "total_steps": event["total_steps"]}
    elif kind == "metric":
        metric_kind = event.get("kind") if event.get("kind") in _METRIC_KINDS else "train"
        step = event.get("step") if isinstance(event.get("step"), int) else None
        data = {k: v for k, v in event.items() if k not in ("type", "v", "kind", "step")}
        db.add(TrainingJobMetric(job_id=job.id, kind=metric_kind, step=step, data=data, created_at=now))
        if metric_kind in ("train", "summary"):
            # The summary carries the run's final step, elapsed time and throughput;
            # its values hold train_loss, not a step loss, so loss stays the last step's.
            job.progress = {**(job.progress or {}), **_progress_from(event)}
        elif metric_kind == "eval" and isinstance(values := event.get("values"), dict):
            eval_loss = values.get("eval_loss")
            if eval_loss is not None:
                job.progress = {**(job.progress or {}), "eval_loss": eval_loss}
    elif kind == "gpu":
        gpus = [g for g in event.get("gpus") or [] if isinstance(g, dict)][:64]
        job.latest_gpus = gpus
        db.add(TrainingJobMetric(job_id=job.id, kind="gpu", step=None, data={"gpus": gpus}, created_at=now))
    elif kind == "artifact":
        job.artifact = {k: event.get(k) for k in _ARTIFACT_FIELDS if k in event}
    elif kind == "answer":
        held_out.record_answer(job, event)
    elif kind == "finished":
        if isinstance(event.get("error"), str) and event["error"]:
            job.error = event["error"][:4000]
        if isinstance(event.get("answer_error"), str) and event["answer_error"] and job.evaluation_id:
            job.held_out_scoring = {**(job.held_out_scoring or {}), "answer_error": event["answer_error"][:2000]}


async def ingest_report(db: AsyncSession, job: TrainingJob, body: dict[str, Any]) -> bool:
    """Apply one runner report (``training/jobs/{id}/events``). The caller commits.

    ``True`` when the report ended the job and staged the scoring of its
    held-out answers: the caller wakes the orchestration once committed.
    """
    if job.status in TRAINING_TERMINAL_STATUSES or job.status == "draft":
        return False
    now = _now()
    job.last_event_at = now
    events = [e for e in (body.get("events") or [])[:MAX_EVENTS_PER_REPORT] if isinstance(e, dict)]
    for event in events:
        _apply_event(db, job, event, now)
    lines = [line[:2000] for line in (body.get("log_lines") or [])[:MAX_LOG_LINES_PER_REPORT] if isinstance(line, str)]
    if lines:
        job.log_tail = ((job.log_tail or []) + lines)[-LOG_TAIL_LINES:]
    status = body.get("status")
    if status == "running" and job.status == "queued":
        job.status = "running"
    component = await db.get(TrainingComponent, job.runner_id) if job.runner_id else None
    if status == "running" and component is not None:
        component.running_job_id = job.id
    if status in TRAINING_TERMINAL_STATUSES:
        if isinstance(body.get("exit_code"), int):
            job.exit_code = body["exit_code"]
        error = None
        if status == "failed" and not job.error:
            tail = (job.log_tail or [])[-15:]
            error = "\n".join(tail) or f"The trainer exited with code {job.exit_code}."
        _finish(job, status, error)
        job.phase = None
        if component is not None and component.running_job_id == job.id:
            component.running_job_id = None
        answer_error = (job.held_out_scoring or {}).get("answer_error")
        return await held_out.import_held_out(db, job, answer_error)
    return False


async def reconcile(db: AsyncSession, job: TrainingJob, now: datetime | None = None) -> bool:
    """Fail a job its runner cannot be finishing; ``True`` when it changed."""
    now = now or _now()
    if job.status == "queued" and job.start_command_id is not None:
        command = await db.get(RunnerCommand, job.start_command_id)
        if command is not None and command.status in ("failed", "timeout", "cancelled"):
            _finish(job, "failed", command.error or f"The runner did not start the job ({command.status}).")
            return True
    if job.status in TRAINING_ACTIVE_STATUSES and job.last_event_at is not None:
        stale_after = timedelta(seconds=max(60, settings.training_stale_after_seconds))
        if now - job.last_event_at > stale_after:
            minutes = int(stale_after.total_seconds() // 60)
            _finish(job, "failed", f"The runner sent nothing about this job for {minutes} minutes.")
            if job.runner_id:
                component = await db.get(TrainingComponent, job.runner_id)
                if component is not None and component.running_job_id == job.id:
                    component.running_job_id = None
            return True
    return False


async def stale_job_sweep(now: datetime | None = None) -> int:
    from app.core.database import async_session

    changed = 0
    async with async_session() as db:
        jobs = (
            await db.execute(
                select(TrainingJob).where(TrainingJob.status.in_(TRAINING_ACTIVE_STATUSES)).with_for_update(skip_locked=True)
            )
        ).scalars().all()
        for job in jobs:
            if await reconcile(db, job, now):
                changed += 1
        await db.commit()
    return changed
