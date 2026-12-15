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

"""The Training planning board: the jobs planned on the runners' GPUs, as items an agent can deliver.

Contract: ``dev-docs/training.md`` > Planning board. A job is one item of the
plan; its **stage** is the board column, derived from its status, its held-out
scoring and its delivery, never stored::

    planned -> queued -> training -> scoring -> review -> delivered
                                 \\-> failed (failed or cancelled)

Each item (:func:`plan_item`) is self-contained: what the job must achieve
(``objective``, ``acceptance_verdict``), what it trains (model, method,
adapter, data), where (the runner and its GPUs, the trainer, what else holds
the runner), how far it is, the verdict, and the **next action**: what a person
or an agent working the board does next, with its reason. ``get_training_job``
serves it to an agent, the board draws it.

The plan raises platform events (``training_job.*``, ``services/platform_events``)
so an agent or a flow wakes on the board instead of polling it:
``planned`` (a draft created or duplicated), ``due`` (a planned start reached,
raised once per start by :func:`due_sweep`), ``status_changed``, ``scored``
(the held-out verdict, once per job, by :func:`scored_sweep`) and
``delivered``. Each is published after the write that raised it is committed.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from app.models.dataset import Dataset
from app.models.evaluation import Evaluation
from app.models.runner import Runner
from app.models.training import (TRAINING_ACCEPTANCE_VERDICTS,
                                 TRAINING_ACTIVE_STATUSES, TRAINING_PRIORITIES,
                                 TrainingComponent, TrainingJob)
from app.services.evaluation.training import held_out
from app.services.evaluation.training.component import (can_start_jobs,
                                                        component_state)
from app.services.runners import is_runner_online
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The board's columns, in delivery order; ``failed`` last.
STAGES: tuple[str, ...] = ("planned", "queued", "training", "scoring", "review", "delivered", "failed")

#: What a person or an agent does next on an item (``next_action.kind``).
NEXT_ACTIONS: tuple[str, ...] = (
    "choose_runner",  # a draft with no runner
    "wait_planned_start",  # planned later
    "wait_runner",  # the runner trains another job, is offline or its trainer cannot start
    "start",  # due, its runner free: start it
    "monitor",  # queued or training
    "wait_scoring",  # the evaluation scores its held-out answers
    "deliver",  # completed, the verdict meets the acceptance (or none asked)
    "review",  # completed, the verdict misses the acceptance, or the scoring failed
    "diagnose",  # failed or cancelled: read the error, run again or drop it
    "none",  # delivered
)

#: Platform event names (``platform_events.TRAINING_JOB_EVENTS``).
EVENT_PLANNED = "training_job.planned"
EVENT_DUE = "training_job.due"
EVENT_STATUS_CHANGED = "training_job.status_changed"
EVENT_SCORED = "training_job.scored"
EVENT_DELIVERED = "training_job.delivered"

#: How far back :func:`scored_sweep` looks for a completed job to announce.
SCORED_LOOKBACK = timedelta(days=7)

#: The board path of a job (the job page).
JOB_PATH = "/evaluations/training/jobs/{id}"

# Verdict rank: a higher rank is a better verdict; chaotic and worse never deliver.
_VERDICT_RANK = {"much_better": 3, "better": 2, "similar": 1, "worse": 0, "chaotic": -1}
_PRIORITY_RANK = {name: rank for rank, name in enumerate(TRAINING_PRIORITIES)}


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


# ── Scoring state ───────────────────────────────────────────────────────────


def announced_scoring(job: TrainingJob) -> dict[str, Any] | None:
    """The scoring outcome :func:`scored_sweep` recorded on the job, once announced."""
    final = (job.held_out_scoring or {}).get("final")
    return final if isinstance(final, dict) else None


async def scoring_state(db: AsyncSession, job: TrainingJob) -> dict[str, Any] | None:
    """Where the held-out scoring stands: ``{status, verdict?, mean_delta?, error?}``; ``None``: not asked.

    An announced outcome is read from the job; a scoring in progress from its
    runs (``held_out.summary``), the only case that reads them.
    """
    if job.evaluation_id is None:
        return None
    final = announced_scoring(job)
    if final is not None:
        return final
    state = job.held_out_scoring or {"status": "waiting"}
    if job.status == "completed" and state.get("status") == "scoring":
        summary = await held_out.summary(db, job) or {}
        comparison = summary.get("comparison") or {}
        return {
            "status": summary.get("status", "scoring"),
            "verdict": comparison.get("verdict"),
            "mean_delta": comparison.get("mean_delta"),
            "error": summary.get("error"),
        }
    if state.get("status") == "waiting" and job.status in ("failed", "cancelled"):
        return {"status": "unanswered", "error": "The job did not complete."}
    return {"status": state.get("status", "waiting"), "error": state.get("error")}


def accepted(job: TrainingJob, scoring: dict[str, Any] | None) -> bool | None:
    """Whether the held-out verdict meets the job's acceptance; ``None`` while unknown.

    No acceptance asked: any completed training is accepted. An acceptance
    asked without a scored verdict (no evaluation, scoring failed) is not met.
    """
    if job.status != "completed":
        return None
    if not job.acceptance_verdict:
        return True
    if scoring is None:
        return False
    if scoring.get("status") in ("waiting", "scoring"):
        return None
    verdict = scoring.get("verdict")
    if verdict not in _VERDICT_RANK:
        return False
    return _VERDICT_RANK[verdict] >= _VERDICT_RANK[job.acceptance_verdict]


def stage_of(job: TrainingJob, scoring: dict[str, Any] | None) -> str:
    """The board column of *job*."""
    if job.delivered_at is not None:
        return "delivered"
    if job.status == "draft":
        return "planned"
    if job.status == "queued":
        return "queued"
    if job.status == "running":
        return "training"
    if job.status in ("failed", "cancelled"):
        return "failed"
    if scoring is not None and scoring.get("status") in ("waiting", "scoring"):
        return "scoring"
    return "review"


# ── Next action ─────────────────────────────────────────────────────────────


def runner_block(
    runner: Runner | None, component: TrainingComponent | None, busy_with: TrainingJob | None
) -> str | None:
    """Why *runner* cannot take a job now, or ``None`` when it can."""
    if runner is None or not runner.is_active:
        return "The job has no runner: choose the runner whose GPUs train it."
    if not is_runner_online(runner):
        return f"The runner {runner.name} is offline."
    refusal = can_start_jobs(component)
    if refusal:
        return refusal
    if busy_with is not None:
        return f"The runner {runner.name} is training '{busy_with.name}'; one job runs at a time."
    return None


def next_action(
    job: TrainingJob,
    *,
    scoring: dict[str, Any] | None,
    runner: Runner | None,
    component: TrainingComponent | None,
    busy_with: TrainingJob | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """What to do next on *job*: ``{kind, reason, tool?}`` (``tool``: the agent tool that does it)."""
    now = now or _now()
    stage = stage_of(job, scoring)
    if stage == "delivered":
        return {"kind": "none", "reason": "Delivered."}
    if stage == "planned":
        if job.runner_id is None:
            return {
                "kind": "choose_runner",
                "reason": "The job has no runner: choose the runner whose GPUs train it.",
                "tool": "update_training_plan",
            }
        if job.planned_start_at is not None and job.planned_start_at > now:
            return {
                "kind": "wait_planned_start",
                "reason": f"Planned to start at {job.planned_start_at.isoformat()}; training_job.due is raised then.",
            }
        blocked = runner_block(runner, component, busy_with)
        if blocked:
            return {
                "kind": "wait_runner",
                "reason": f"{blocked} Wait for training_job.status_changed on this runner.",
            }
        return {"kind": "start", "reason": "Due and its runner is free: start it.", "tool": "start_training_job"}
    if stage in ("queued", "training"):
        return {"kind": "monitor", "reason": "On its runner: training_job.status_changed reports its end."}
    if stage == "scoring":
        return {
            "kind": "wait_scoring",
            "reason": "The evaluation scores its held-out answers: training_job.scored reports the verdict.",
        }
    if stage == "failed":
        return {
            "kind": "diagnose",
            "reason": (
                "It ended "
                + job.status
                + (f": {job.error.splitlines()[-1][:300]}" if job.error else ".")
                + " Read the error and the log tail, then run it again (rerun_training_job) or leave it."
            ),
            "tool": "rerun_training_job",
        }
    # review
    if accepted(job, scoring):
        return {
            "kind": "deliver",
            "reason": (
                "Completed and accepted"
                + (f" (verdict {scoring.get('verdict')})" if scoring and scoring.get("verdict") else "")
                + ": serve the adapter, then deliver it with a note saying where."
            ),
            "tool": "deliver_training_job",
        }
    verdict = (scoring or {}).get("verdict")
    if verdict:
        reason = f"The held-out verdict is {verdict}, below the acceptance ({job.acceptance_verdict})."
    elif scoring is None:
        reason = f"The acceptance ({job.acceptance_verdict}) needs a held-out scoring the job did not ask."
    else:
        reason = f"The held-out scoring ended {scoring.get('status')}: {scoring.get('error') or 'no verdict'}."
    return {
        "kind": "review",
        "reason": reason + " Deliver it anyway, or plan another run with other settings.",
        "tool": "deliver_training_job",
    }


# ── Items ───────────────────────────────────────────────────────────────────


class _Context:
    """What the items of one plan read once: runners, trainers, datasets, evaluations, busy runners."""

    def __init__(self) -> None:
        self.runners: dict[uuid.UUID, Runner] = {}
        self.components: dict[uuid.UUID, TrainingComponent] = {}
        self.datasets: dict[uuid.UUID, str] = {}
        self.evaluations: dict[uuid.UUID, str] = {}
        self.active: dict[uuid.UUID, TrainingJob] = {}

    @classmethod
    async def load(cls, db: AsyncSession, jobs: Iterable[TrainingJob]) -> _Context:
        ctx = cls()
        jobs = list(jobs)
        runner_ids = {j.runner_id for j in jobs if j.runner_id}
        if runner_ids:
            for runner in (await db.execute(select(Runner).where(Runner.id.in_(runner_ids)))).scalars():
                ctx.runners[runner.id] = runner
            for component in (
                await db.execute(select(TrainingComponent).where(TrainingComponent.runner_id.in_(runner_ids)))
            ).scalars():
                ctx.components[component.runner_id] = component
            for active in (
                await db.execute(
                    select(TrainingJob).where(
                        TrainingJob.runner_id.in_(runner_ids), TrainingJob.status.in_(TRAINING_ACTIVE_STATUSES)
                    )
                )
            ).scalars():
                if active.runner_id is not None:
                    ctx.active[active.runner_id] = active
        dataset_ids = {j.dataset_id for j in jobs if j.dataset_id}
        if dataset_ids:
            ctx.datasets = dict(
                (await db.execute(select(Dataset.id, Dataset.name).where(Dataset.id.in_(dataset_ids)))).tuples().all()
            )
        evaluation_ids = {j.evaluation_id for j in jobs if j.evaluation_id}
        if evaluation_ids:
            ctx.evaluations = dict(
                (await db.execute(select(Evaluation.id, Evaluation.name).where(Evaluation.id.in_(evaluation_ids))))
                .tuples()
                .all()
            )
        return ctx


def _runner_summary(ctx: _Context, job: TrainingJob) -> dict[str, Any] | None:
    if job.runner_id is None:
        return None
    runner = ctx.runners.get(job.runner_id)
    component = ctx.components.get(job.runner_id)
    busy = ctx.active.get(job.runner_id)
    gpus = [
        {k: g.get(k) for k in ("index", "name", "memory_total_mb", "memory_total") if k in g}
        for g in (component.gpus or [] if component else [])
        if isinstance(g, dict)
    ]
    return {
        "id": str(job.runner_id),
        "name": runner.name if runner else None,
        "online": bool(runner and is_runner_online(runner)),
        "gpus": gpus,
        "trainer_version": component.installed_version if component else None,
        "trainer_state": component_state(component) if runner else None,
        "busy_with": (
            {"job_id": str(busy.id), "name": busy.name, "status": busy.status}
            if busy is not None and busy.id != job.id
            else None
        ),
    }


def _item(job: TrainingJob, ctx: _Context, scoring: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    runner = ctx.runners.get(job.runner_id) if job.runner_id else None
    busy = ctx.active.get(job.runner_id) if job.runner_id else None
    if busy is not None and busy.id == job.id:
        busy = None
    progress = job.progress or {}
    return {
        "id": str(job.id),
        "name": job.name,
        "description": job.description,
        "stage": stage_of(job, scoring),
        "status": job.status,
        "objective": job.objective,
        "priority": job.priority or "normal",
        "planned_start_at": _iso(job.planned_start_at),
        "acceptance_verdict": job.acceptance_verdict,
        "training": {
            "method": job.method,
            "base_model": job.base_model,
            "adapter": job.adapter,
            "hyperparameters": job.hyperparameters or {},
            "lora_target_modules": job.lora_target_modules or "all-linear",
            "lora_target_parameters": job.lora_target_parameters or None,
            "trust_remote_code": bool(job.trust_remote_code),
        },
        "data": {
            "dataset_id": str(job.dataset_id) if job.dataset_id else None,
            "dataset_name": ctx.datasets.get(job.dataset_id) if job.dataset_id else None,
            "dataset_version": job.dataset_version,
            "family": job.dataset_family,
            "train_rows": job.train_rows,
            "eval_rows": job.eval_rows,
            "source_run_id": str(job.source_run_id) if job.source_run_id else None,
        },
        "runner": _runner_summary(ctx, job),
        "evaluation": (
            {"id": str(job.evaluation_id), "name": ctx.evaluations.get(job.evaluation_id)}
            if job.evaluation_id
            else None
        ),
        "progress": {
            k: progress.get(k)
            for k in ("percentage", "step", "total_steps", "loss", "eval_loss", "elapsed_s", "remaining_s")
            if progress.get(k) is not None
        },
        "phase": job.phase,
        "scoring": scoring,
        "accepted": accepted(job, scoring),
        "artifact": job.artifact,
        "error": job.error,
        "delivered_at": _iso(job.delivered_at),
        "delivery_note": job.delivery_note,
        "started_at": _iso(job.started_at),
        "finished_at": _iso(job.finished_at),
        "created_at": _iso(job.created_at),
        "next_action": next_action(
            job,
            scoring=scoring,
            runner=runner,
            component=ctx.components.get(job.runner_id) if job.runner_id else None,
            busy_with=busy,
            now=now,
        ),
        "path": JOB_PATH.format(id=job.id),
    }


async def plan_item(db: AsyncSession, job: TrainingJob, now: datetime | None = None) -> dict[str, Any]:
    """One job as a self-contained plan item."""
    ctx = await _Context.load(db, [job])
    return _item(job, ctx, await scoring_state(db, job), now or _now())


def sort_key(item: dict[str, Any]) -> tuple:
    """Board order inside a column: most urgent first, then the earliest planned start, then the oldest."""
    return (
        -_PRIORITY_RANK.get(item.get("priority") or "normal", 1),
        item.get("planned_start_at") or "9999",
        item.get("created_at") or "",
    )


async def load_plan(
    db: AsyncSession,
    *,
    stages: Iterable[str] | None = None,
    runner_id: uuid.UUID | None = None,
    limit: int = 500,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """The plan's items, most recent jobs first in the read (``limit``), sorted by :func:`sort_key`."""
    query = select(TrainingJob).order_by(TrainingJob.created_at.desc()).limit(limit)
    if runner_id is not None:
        query = query.where(TrainingJob.runner_id == runner_id)
    jobs = list((await db.execute(query)).scalars().all())
    ctx = await _Context.load(db, jobs)
    now = now or _now()
    wanted = set(stages) if stages else None
    items = []
    for job in jobs:
        item = _item(job, ctx, await scoring_state(db, job), now)
        if wanted is None or item["stage"] in wanted:
            items.append(item)
    items.sort(key=sort_key)
    return items


async def next_startable(
    db: AsyncSession, *, runner_id: uuid.UUID | None = None, now: datetime | None = None
) -> dict[str, Any] | None:
    """The plan item to start next (``next_action.kind == "start"``), optionally on one runner; ``None``: none."""
    now = now or _now()
    query = select(TrainingJob).where(TrainingJob.status == "draft", TrainingJob.delivered_at.is_(None))
    if runner_id is not None:
        query = query.where(TrainingJob.runner_id == runner_id)
    jobs = list((await db.execute(query)).scalars().all())
    ctx = await _Context.load(db, jobs)
    items = [_item(job, ctx, None, now) for job in jobs]
    startable = sorted((i for i in items if i["next_action"]["kind"] == "start"), key=sort_key)
    return startable[0] if startable else None


# ── Events ──────────────────────────────────────────────────────────────────


def event_data(
    job: TrainingJob, *, previous_status: str | None = None, scoring: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The payload of a ``training_job.*`` event about *job* (routing and plan fields only)."""
    stage = stage_of(job, scoring)
    return {
        "object_type": "training_job",
        "job_id": str(job.id),
        "name": job.name,
        "status": job.status,
        "previous_status": previous_status,
        "stage": stage,
        "priority": job.priority or "normal",
        "runner_id": str(job.runner_id) if job.runner_id else None,
        "base_model": job.base_model,
        "method": job.method,
        "evaluation_id": str(job.evaluation_id) if job.evaluation_id else None,
        "planned_start_at": _iso(job.planned_start_at),
        "verdict": (scoring or {}).get("verdict"),
        "accepted": accepted(job, scoring) if scoring is not None or job.status == "completed" else None,
    }


async def publish(name: str, job: TrainingJob, **kwargs: Any) -> None:
    """Raise ``training_job.*`` event *name* about *job*. Call it after the commit; never raises."""
    from app.services import platform_events

    try:
        await platform_events.publish(name, event_data(job, **kwargs))
    except Exception as exc:  # pragma: no cover - publish never raises; a publisher never fails its writer
        logger.warning("Training event %s not published for %s: %s", name, job.id, exc)


async def announce_status(job: TrainingJob, previous_status: str | None) -> None:
    """``training_job.status_changed`` when *job*'s status differs from *previous_status*."""
    if previous_status is not None and job.status != previous_status:
        await publish(EVENT_STATUS_CHANGED, job, previous_status=previous_status)


# ── Sweeps (the scheduler, next to ``jobs.stale_job_sweep``) ────────────────


async def due_sweep(now: datetime | None = None) -> int:
    """Raise ``training_job.due`` once per planned start reached; the count raised."""
    from app.core.database import async_session

    now = now or _now()
    due: list[TrainingJob] = []
    async with async_session() as db:
        jobs = (
            (
                await db.execute(
                    select(TrainingJob)
                    .where(
                        TrainingJob.status == "draft",
                        TrainingJob.planned_start_at.is_not(None),
                        TrainingJob.planned_start_at <= now,
                        TrainingJob.due_event_at.is_(None),
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        for job in jobs:
            job.due_event_at = now
            due.append(job)
        await db.commit()
        for job in due:
            await publish(EVENT_DUE, job)
    return len(due)


async def scored_sweep(now: datetime | None = None) -> int:
    """Record and raise ``training_job.scored`` for every recent completed job whose scoring ended; the count.

    Recent: finished in the last :data:`SCORED_LOOKBACK`, so the first sweep
    after an upgrade does not announce the verdicts of old jobs.
    """
    from app.core.database import async_session

    now = now or _now()
    raised = 0
    async with async_session() as db:
        jobs = (
            (
                await db.execute(
                    select(TrainingJob)
                    .where(
                        TrainingJob.status == "completed",
                        TrainingJob.evaluation_id.is_not(None),
                        TrainingJob.finished_at >= now - SCORED_LOOKBACK,
                        sa.func.json_extract_path(TrainingJob.held_out_scoring, "final").is_(None),
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        ended: list[tuple[TrainingJob, dict[str, Any]]] = []
        for job in jobs:
            if announced_scoring(job) is not None:
                continue
            state = await scoring_state(db, job)
            if state is None or state.get("status") in ("waiting", "scoring"):
                continue
            final = {
                "status": state.get("status"),
                "verdict": state.get("verdict"),
                "mean_delta": state.get("mean_delta"),
                "error": state.get("error"),
                "announced_at": _now().isoformat(),
            }
            # A new dict: the JSON column is not mutation-tracked.
            job.held_out_scoring = {**(job.held_out_scoring or {}), "final": final}
            ended.append((job, final))
        await db.commit()
        for job, final in ended:
            await publish(EVENT_SCORED, job, scoring=final)
            raised += 1
    return raised


def vocabularies() -> dict[str, Any]:
    """The plan's vocabularies, for the board and the agent tools."""
    return {
        "stages": list(STAGES),
        "priorities": list(TRAINING_PRIORITIES),
        "acceptance_verdicts": list(TRAINING_ACCEPTANCE_VERDICTS),
        "next_actions": list(NEXT_ACTIONS),
    }
