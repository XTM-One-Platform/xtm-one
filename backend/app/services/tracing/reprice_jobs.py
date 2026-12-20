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

"""The reprice of NULL-cost traces as a background job (#6346).

``POST /settings/model-pricing/reprice`` ran ``reprice_null_costs`` inside the
request: a backlog of a few thousand traces outlived the request limit, the
ingress cut the request and the page still read "Traces repriced". A real run
now starts one job here and answers at once with its status; the job runs on a
session of its own, batch by batch (each batch commits, as before), writes its
running totals after every batch, and audits what it applied when it ends,
failed or not. ``GET /settings/model-pricing/reprice`` reads the status.

One job at a time on the platform: a Redis lock (``nx``, with a TTL a dead
process cannot outlive) and this process's own task set. The status lives in
Redis for every pod to read, and in this process as a fallback.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from app.core.utils import format_exception_message
from app.services.tracing.repricing import RepriceInterruptedError, RepriceNullCostsResult, reprice_null_costs

logger = logging.getLogger(__name__)

#: The Redis key of the job status, and the one that keeps a second job out.
STATUS_KEY = "model-pricing:reprice-job"
LOCK_KEY = "model-pricing:reprice-lock"
STATUS_TTL_SECONDS = 7 * 24 * 3600
#: The lock outlives no dead process for longer than this; the job refreshes it after every batch.
LOCK_TTL_SECONDS = 15 * 60
#: What a second start is answered while a job runs.
BUSY_DETAIL = "A reprice of the traces is already running: wait for it to end."
#: The error of a job that ended without reaching its normal end (task cancelled, process gone).
INTERRUPTED_ERROR = "The reprice was interrupted before its end (process stopped); start it again."

_LOCAL: dict[str, Any] = {"status": None}
_JOBS: set[asyncio.Task[Any]] = set()


class RepriceBusyError(RuntimeError):
    """A reprice job already runs."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


def _counts(result: RepriceNullCostsResult) -> dict[str, int]:
    return {
        "traces_updated": result.traces_updated,
        "spans_updated": result.spans_updated,
        "traces_skipped_no_price": result.traces_skipped_no_price,
        "traces_skipped_no_usage": result.traces_skipped_no_usage,
        "traces_skipped_effective_from": result.traces_skipped_effective_from,
        "spans_skipped_no_price": result.spans_skipped_no_price,
        "spans_skipped_no_usage": result.spans_skipped_no_usage,
        "spans_skipped_effective_from": result.spans_skipped_effective_from,
        "days_reaggregated": result.days_reaggregated,
    }


def new_status(job_id: str, actor: Any, *, model: str | None, enforce_effective_from: bool) -> dict[str, Any]:
    return {
        "id": job_id,
        "state": "running",
        "model": model,
        "enforce_effective_from": enforce_effective_from,
        "started_by": getattr(actor, "email", None) or str(getattr(actor, "id", "")),
        "started_at": _now(),
        "finished_at": None,
        "updated_at": _now(),
        "counts": _counts(RepriceNullCostsResult()),
        "error": None,
    }


async def _write_status(status: dict[str, Any]) -> None:
    status["updated_at"] = _now()
    _LOCAL["status"] = status
    try:
        client = await _redis()
        await client.set(STATUS_KEY, json.dumps(status), ex=STATUS_TTL_SECONDS)
    except Exception:
        logger.info("Model pricing reprice: status kept in this process only", exc_info=True)


def _ended_if_stale(status: dict[str, Any] | None) -> dict[str, Any] | None:
    """A ``running`` status no batch refreshed for longer than the lock TTL is an interrupted job.

    A hard kill (OOM, eviction) never reaches the job's own end: its status would read ``running``
    for the whole status TTL and keep the page busy, while its lock already expired.
    """
    if status is None or status.get("state") != "running":
        return status
    try:
        updated = datetime.fromisoformat(status["updated_at"])
    except (KeyError, TypeError, ValueError):
        return status
    if (datetime.now(UTC) - updated).total_seconds() <= LOCK_TTL_SECONDS:
        return status
    ended = dict(status)
    ended["state"] = "failed"
    ended["error"] = INTERRUPTED_ERROR
    ended["finished_at"] = ended.get("finished_at") or status["updated_at"]
    return ended


async def read_status() -> dict[str, Any] | None:
    """The last job's status (any pod), or None when no job ran in the status TTL.

    A job left ``running`` by a process that died is answered ``failed`` (:data:`INTERRUPTED_ERROR`).
    """
    try:
        client = await _redis()
        raw = await client.get(STATUS_KEY)
        if raw:
            stored: dict[str, Any] = json.loads(raw)
            return _ended_if_stale(stored)
    except Exception:
        logger.info("Model pricing reprice: status read from this process only", exc_info=True)
    local: dict[str, Any] | None = _LOCAL["status"]
    return _ended_if_stale(local)


async def _take_lock(owner: str) -> bool:
    if any(not task.done() for task in _JOBS):
        return False
    try:
        client = await _redis()
        return bool(await client.set(LOCK_KEY, owner, nx=True, ex=LOCK_TTL_SECONDS))
    except Exception:
        return True  # no Redis: this process's own guard above


async def _refresh_lock(owner: str) -> None:
    try:
        client = await _redis()
        await client.set(LOCK_KEY, owner, ex=LOCK_TTL_SECONDS)
    except Exception:
        logger.info("Model pricing reprice: lock not refreshed in Redis", exc_info=True)


async def _release_lock() -> None:
    try:
        client = await _redis()
        await client.delete(LOCK_KEY)
    except Exception:
        logger.info("Model pricing reprice: lock not released in Redis (its TTL ends it)", exc_info=True)


def summary_of(status: dict[str, Any]) -> str:
    counts = status["counts"]
    model = status.get("model")
    text = f"{counts['traces_updated']} traces, {counts['spans_updated']} spans" + (f", model={model}" if model else "")
    if status["state"] == "failed":
        return f"Repricing of NULL-cost traces failed after {text} were repriced"
    return f"Repriced NULL-cost traces ({text})"


async def _audit(sessions: Any, actor_id: uuid.UUID, status: dict[str, Any]) -> None:
    """One audit row for the job, whatever its end: what it applied. Best effort."""
    from app.models.user import User
    from app.services.audit import log_audit

    try:
        async with sessions() as db:
            actor = await db.get(User, actor_id)
            if actor is None:
                return
            await log_audit(
                db,
                user=actor,
                action="configure",
                entity_type="observability",
                entity_id=status["id"],
                entity_name="Model Pricing",
                summary=summary_of(status),
                details={
                    "job": status["id"],
                    "state": status["state"],
                    "counts": status["counts"],
                    "error": status["error"],
                    "started_at": status["started_at"],
                    "finished_at": status["finished_at"],
                },
            )
            await db.commit()
    except Exception:
        logger.error("Model pricing reprice job %s: audit row not written", status["id"], exc_info=True)


async def run_job(status: dict[str, Any], actor_id: uuid.UUID, owner: str, *, sessions: Any = None) -> dict[str, Any]:
    """Run one job to its end; the final status. A failure is the status's ``error``.

    A cancelled task (shutdown) ends ``failed`` with :data:`INTERRUPTED_ERROR`, written and audited,
    then re-raises the cancellation.
    """
    if sessions is None:
        from app.core.database import async_session as sessions

    async def progress(result: RepriceNullCostsResult) -> None:
        status["counts"] = _counts(result)
        await _write_status(status)
        await _refresh_lock(owner)

    cancelled: asyncio.CancelledError | None = None
    try:
        async with sessions() as db:
            result = await reprice_null_costs(
                db,
                model=status["model"],
                enforce_effective_from=status["enforce_effective_from"],
                on_batch=progress,
            )
        status["counts"] = _counts(result)
        status["state"] = "done"
    except asyncio.CancelledError as exc:
        # A shutdown cancels the task: CancelledError is no Exception, the job still ends as failed.
        logger.warning("Model pricing reprice job %s interrupted (task cancelled)", status["id"])
        cancelled = exc
        status["state"] = "failed"
        status["error"] = INTERRUPTED_ERROR
    except Exception as exc:
        logger.error(
            "Model pricing reprice job %s failed: %s", status["id"], format_exception_message(exc), exc_info=True
        )
        if isinstance(exc, RepriceInterruptedError):
            status["counts"] = _counts(exc.result)
        status["state"] = "failed"
        status["error"] = format_exception_message(exc)
    finally:
        status["finished_at"] = _now()
        await _write_status(status)
        await _release_lock()
    if status["state"] == "done" or status["counts"]["traces_updated"] or status["counts"]["spans_updated"]:
        await _audit(sessions, actor_id, status)
    if cancelled is not None:
        raise cancelled
    return status


async def start(actor: Any, *, model: str | None, enforce_effective_from: bool) -> dict[str, Any]:
    """Start a job in the background as *actor* (an administrator); its first status.

    :class:`RepriceBusyError` when one runs.
    """
    job_id = str(uuid.uuid4())
    if not await _take_lock(job_id):
        raise RepriceBusyError(BUSY_DETAIL)
    status = new_status(job_id, actor, model=model, enforce_effective_from=enforce_effective_from)
    await _write_status(status)
    task = asyncio.create_task(run_job(status, actor.id, job_id), name=f"model-pricing-reprice:{job_id}")
    _JOBS.add(task)
    task.add_done_callback(_JOBS.discard)
    return dict(status)
