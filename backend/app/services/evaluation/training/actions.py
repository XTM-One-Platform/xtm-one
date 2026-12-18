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

"""The training plan's actions, as a person: what the agent tools and the flow nodes do.

Contract: ``dev-docs/training.md`` > Planning board. Each action runs in a
session of its own as one user (the agent's, or the flow's owner), with the
rules of the REST routes it mirrors (``api/v1/evaluation_training.py``): an
administrator only, the agentic licence to create, start or run again (as
``require_agentic_ai``), runners turned on to start, an audit entry, and the
``training_job.*`` event published after the commit. The agent tools
(``builtin_tools/training.py``) and the flow nodes (``flow_runner``) both call
these, so neither re-spells a rule.

Each returns a JSON-ready dict; a refusal raises :class:`TrainingActionError`
with the reason a person or an agent can act on.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.training import TrainingJob
from app.models.user import User
from app.services.evaluation.training import jobs as job_service
from app.services.evaluation.training import plan as training_plan

#: Most items one listing returns.
MAX_LIST = 200
#: Log lines ``get`` returns: the end of the tail, where a failure says why.
LOG_LINES = 40


class TrainingActionError(Exception):
    """A training action refused; the message says why."""


@asynccontextmanager
async def _as_admin(user_id: Any) -> AsyncIterator[tuple[AsyncSession, User]]:
    """A session and the acting administrator; refused for anyone else (training is administrators')."""
    from app.core.database import async_session

    try:
        uid = uuid.UUID(str(user_id))
    except ValueError as exc:
        raise TrainingActionError("Training needs an authenticated administrator.") from exc
    async with async_session() as db:
        user = await db.get(User, uid)
        if user is None or not user.is_active or not user.is_admin:
            raise TrainingActionError("Only administrators can read or change training jobs.")
        yield db, user


async def _job(db: AsyncSession, job_id: Any, *, lock: bool = False) -> TrainingJob:
    try:
        jid = uuid.UUID(str(job_id).strip())
    except ValueError as exc:
        raise TrainingActionError("job_id is not a training job id.") from exc
    query = select(TrainingJob).where(TrainingJob.id == jid)
    if lock:
        query = query.with_for_update()
    job = await db.scalar(query)
    if job is None:
        raise TrainingActionError("No training job has this id.")
    return job


async def _licensed(db: AsyncSession) -> None:
    """The agentic licence and AI state, as ``require_agentic_ai`` asks them of the REST routes."""
    from app.api.deps import require_agentic_ai

    try:
        await require_agentic_ai(db)
    except HTTPException as exc:
        raise TrainingActionError(str(exc.detail)) from exc


def _runners_on() -> None:
    from app.core.config import settings

    if not settings.runners_enabled:
        raise TrainingActionError("Runners are turned off on this platform: no job can start.")


async def _audit(db: AsyncSession, user: User, job: TrainingJob, action: str, summary: str, **details: Any) -> None:
    from app.services.audit import log_audit

    await log_audit(
        db,
        user=user,
        action=action,
        entity_type="training_job",
        entity_id=str(job.id),
        entity_name=job.name,
        summary=summary,
        details=details or None,
    )


# ── Reads ───────────────────────────────────────────────────────────────────


async def list_plan(
    user_id: Any, *, stages: list[str] | None = None, runner_id: Any = None, limit: int = 50
) -> dict[str, Any]:
    unknown = sorted(set(stages or []) - set(training_plan.STAGES))
    if unknown:
        raise TrainingActionError(f"Unknown stage(s) {unknown}; stages: {', '.join(training_plan.STAGES)}.")
    rid = _optional_uuid(runner_id, "runner_id")
    async with _as_admin(user_id) as (db, _user):
        items = await training_plan.load_plan(db, stages=stages or None, runner_id=rid)
    limit = max(1, min(int(limit or 50), MAX_LIST))
    counts: dict[str, int] = {stage: 0 for stage in training_plan.STAGES}
    for item in items:
        counts[item["stage"]] += 1
    return {"counts": counts, "count": len(items), "items": items[:limit], "truncated": len(items) > limit}


async def get(user_id: Any, job_id: Any) -> dict[str, Any]:
    async with _as_admin(user_id) as (db, _user):
        job = await _job(db, job_id)
        previous = job.status
        if await job_service.reconcile(db, job):
            await db.commit()
            await training_plan.announce_status(job, previous)
        item = await training_plan.plan_item(db, job)
        item["log_tail"] = (job.log_tail or [])[-LOG_LINES:]
        item["system_prompt"] = job.system_prompt
        return item


async def next_job(user_id: Any, *, runner_id: Any = None) -> dict[str, Any] | None:
    rid = _optional_uuid(runner_id, "runner_id")
    async with _as_admin(user_id) as (db, _user):
        return await training_plan.next_startable(db, runner_id=rid)


# ── Writes ──────────────────────────────────────────────────────────────────


async def plan_job(user_id: Any, spec: dict[str, Any]) -> dict[str, Any]:
    """Create a draft job, its plan included (``POST /jobs``)."""
    async with _as_admin(user_id) as (db, user):
        await _licensed(db)
        try:
            job = await job_service.create_job(db, user.id, spec)
        except (job_service.TrainingJobInvalidError, job_service.TrainingNotFoundError) as exc:
            await db.rollback()
            raise TrainingActionError(str(exc)) from exc
        await _audit(db, user, job, "create", f"Created training job '{job.name}' ({job.method}, {job.base_model})")
        await db.commit()
        await db.refresh(job)
        await training_plan.publish(training_plan.EVENT_PLANNED, job)
        return await training_plan.plan_item(db, job)


async def update_plan(user_id: Any, job_id: Any, fields: dict[str, Any]) -> dict[str, Any]:
    """Change a job's plan (objective, priority, planned start, acceptance) and, on a draft, its runner."""
    async with _as_admin(user_id) as (db, user):
        job = await _job(db, job_id, lock=True)
        plan_fields = {k: v for k, v in fields.items() if k in job_service.PLAN_FIELDS}
        if plan_fields and job.delivered_at is not None:
            raise TrainingActionError("A delivered job's plan no longer changes.")
        try:
            if "runner_id" in fields:
                if job.status != "draft":
                    raise TrainingActionError("Only a draft job changes runner.")
                rid = _optional_uuid(fields["runner_id"], "runner_id")
                if rid is not None:
                    await job_service.active_runner(db, rid)
                job.runner_id = rid
            job_service.apply_plan(job, plan_fields)
        except (job_service.TrainingJobInvalidError, job_service.TrainingNotFoundError) as exc:
            await db.rollback()
            raise TrainingActionError(str(exc)) from exc
        await _audit(db, user, job, "update", f"Updated the plan of training job '{job.name}'")
        await db.commit()
        await db.refresh(job)
        return await training_plan.plan_item(db, job)


async def start(user_id: Any, job_id: Any) -> dict[str, Any]:
    """Send a draft to its runner (``POST /jobs/{id}/start``)."""
    _runners_on()
    async with _as_admin(user_id) as (db, user):
        await _licensed(db)
        job = await _job(db, job_id, lock=True)
        previous = job.status
        try:
            await job_service.start_job(db, job, user.id)
        except job_service.TrainingJobError as exc:
            await db.rollback()
            raise TrainingActionError(str(exc)) from exc
        await _audit(
            db,
            user,
            job,
            "trigger",
            f"Started training job '{job.name}'",
            runner_id=str(job.runner_id),
            trainer_version=job.trainer_version,
        )
        await db.commit()
        await db.refresh(job)
        await training_plan.announce_status(job, previous)
        return await training_plan.plan_item(db, job)


async def cancel(user_id: Any, job_id: Any) -> dict[str, Any]:
    """Stop a queued or running job (``POST /jobs/{id}/cancel``)."""
    async with _as_admin(user_id) as (db, user):
        job = await _job(db, job_id, lock=True)
        previous = job.status
        try:
            await job_service.cancel_job(db, job, user.id)
        except job_service.TrainingJobError as exc:
            await db.rollback()
            raise TrainingActionError(str(exc)) from exc
        await _audit(db, user, job, "cancel", f"Cancelled training job '{job.name}'")
        await db.commit()
        await db.refresh(job)
        await training_plan.announce_status(job, previous)
        return await training_plan.plan_item(db, job)


async def rerun(
    user_id: Any, job_id: Any, *, start_now: bool = True, changes: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Duplicate a job as a draft (its settings, split and plan), optionally with plan changes, and start it.

    The copy is returned whether or not it started: ``started`` says, and
    ``start_error`` why not (its runner busy or offline: it waits on the board).
    """
    async with _as_admin(user_id) as (db, user):
        await _licensed(db)
        source = await _job(db, job_id)
        copy = job_service.duplicate_job(source, user.id)
        try:
            job_service.apply_plan(copy, {k: v for k, v in (changes or {}).items() if k in job_service.PLAN_FIELDS})
        except job_service.TrainingJobInvalidError as exc:
            raise TrainingActionError(str(exc)) from exc
        db.add(copy)
        await db.flush()
        await _audit(db, user, copy, "create", f"Duplicated training job '{source.name}'")
        await db.commit()
        await db.refresh(copy)
        copy_id = copy.id
        await training_plan.publish(training_plan.EVENT_PLANNED, copy)
    started, start_error = False, None
    if start_now:
        try:
            item = await start(user_id, copy_id)
            started = True
        except TrainingActionError as exc:
            start_error = str(exc)
    if not started:
        async with _as_admin(user_id) as (db, _user):
            item = await training_plan.plan_item(db, await _job(db, copy_id))
    return {**item, "started": started, "start_error": start_error, "rerun_of": str(job_id)}


async def deliver(user_id: Any, job_id: Any, note: Any = None) -> dict[str, Any]:
    """Mark a completed job delivered, with a note (``POST /jobs/{id}/deliver``)."""
    async with _as_admin(user_id) as (db, user):
        job = await _job(db, job_id, lock=True)
        try:
            job_service.deliver_job(job, note)
        except (job_service.TrainingJobError, job_service.TrainingJobInvalidError) as exc:
            await db.rollback()
            raise TrainingActionError(str(exc)) from exc
        await _audit(db, user, job, "update", f"Delivered training job '{job.name}'")
        await db.commit()
        await db.refresh(job)
        await training_plan.publish(training_plan.EVENT_DELIVERED, job)
        return await training_plan.plan_item(db, job)


def _optional_uuid(value: Any, name: str) -> uuid.UUID | None:
    if value in (None, ""):
        return None
    try:
        return uuid.UUID(str(value).strip())
    except ValueError as exc:
        raise TrainingActionError(f"{name} is not an id.") from exc
