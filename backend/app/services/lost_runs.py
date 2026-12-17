# SPDX-License-Identifier: Apache-2.0

"""The assignment runs whose trigger was lost, listed in Platform Health with a re-run (#5738).

A run is lost when no worker started it before its queue bound (``expired_not_started``, the cause
``deadline_exceeded_before_start``), or when its deadline was lost to worker restarts and it was never
resumed (``lost_to_restarts``), or when it records a pushed delivery the overlap guard dropped behind a
started run with the event queue off (``overlap_suppressed``, #5934), and nothing queued it again. Its event, timer or schedule fire is gone:
nobody re-sends it.

:func:`lost_runs` lists those of the last :data:`LOOKBACK_SECONDS` with what the owning fleet needs to
act: the assignment and its name, the trigger kind, the correlation key or event reference and the trigger payload.
The Platform Health check ``xtm_one.runs_lost_unstarted`` shows them, and :func:`rerun` replays one of
them once with its own trigger payload, on an administrator's request (the Platform Health re-run
action) or through the ``rerun_lost_run`` agent tool, for an administrator or the manager of the run's
assignment (#6042). Nothing is replayed automatically: a lost run is re-run by a person or a fleet that knows
whether its trigger still holds.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select

logger = logging.getLogger(__name__)

#: How far back a lost run is listed.
LOOKBACK_SECONDS = 24 * 3600
#: Lost runs read at most per listing.
READ_LIMIT = 500
#: Lost runs carried at most in the Platform Health evidence.
LOST_SAMPLES = 20
#: Characters of a trigger payload kept in the listing.
PAYLOAD_CHARS = 2000
#: ``trigger_context`` key a run queued again carries (the id of the new run).
REQUEUED_AS_KEY = "requeued_as"


def _reference(run: Any) -> str | None:
    """The correlation key or event reference of *run*'s trigger, what its fleet re-drives it by."""
    payload = run.trigger_payload if isinstance(run.trigger_payload, dict) else {}
    context = run.trigger_context if isinstance(run.trigger_context, dict) else {}
    raw_data = payload.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    for value in (
        payload.get("correlation_key"),
        data.get("correlation_key"),
        context.get("correlation_key"),
        context.get("event_id"),
        context.get("event"),
    ):
        if isinstance(value, str) and value:
            return value[:200]
    return None


def _payload(run: Any) -> Any:
    import json

    payload = run.trigger_payload
    if payload is None:
        return None
    text = json.dumps(payload, default=str)
    return payload if len(text) <= PAYLOAD_CHARS else text[:PAYLOAD_CHARS]


def _cause(run: Any, context: dict[str, Any], lost_key: str, suppressed: str) -> str:
    """Why *run*'s trigger is lost: ``lost_to_restarts``, ``overlap_suppressed`` (#5934) or ``expired_not_started``."""
    if context.get(lost_key):
        return "lost_to_restarts"
    if getattr(run, "stop_reason", None) == suppressed:
        return "overlap_suppressed"
    return "expired_not_started"


async def _assignment_names(db: Any, ids: set[Any]) -> dict[Any, str]:
    """The name of each assignment of *ids*, what a person reads a lost run by (UX round 1 B2 on #5825)."""
    from app.models.assignment import Assignment

    if not ids:
        return {}
    rows = (await db.execute(select(Assignment.id, Assignment.name).where(Assignment.id.in_(ids)))).all()
    return {row[0]: row[1] for row in rows}


async def lost_runs(db: Any, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """The lost runs of the last day, oldest first (see the module)."""
    from app.models.assignment import AssignmentRun
    from app.services.assignment_engine import (
        EXPIRED_NOT_STARTED_STOP_REASON,
        OVERLAP_SUPPRESSED_STOP_REASON,
        is_lost_run,
    )
    from app.services.assignment_run_resume import LOST_TO_RESTARTS_KEY

    now = now or datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(AssignmentRun)
                .where(
                    or_(
                        AssignmentRun.stop_reason.in_(
                            (EXPIRED_NOT_STARTED_STOP_REASON, OVERLAP_SUPPRESSED_STOP_REASON)
                        ),
                        AssignmentRun.trigger_context[LOST_TO_RESTARTS_KEY].isnot(None),
                    ),
                    # Re-queued runs are left out in SQL, before the READ_LIMIT cut: after an incident the
                    # #4347 and #3378 replays re-queue most of them, and they must not crowd out the runs
                    # still lost (review on #5825).
                    AssignmentRun.trigger_context[REQUEUED_AS_KEY].is_(None),
                    AssignmentRun.completed_at >= now - timedelta(seconds=LOOKBACK_SECONDS),
                )
                .order_by(AssignmentRun.completed_at.asc())
                .limit(READ_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    lost_rows = [run for run in rows if is_lost_run(run)]
    names = await _assignment_names(db, {run.assignment_id for run in lost_rows if run.assignment_id})
    lost: list[dict[str, Any]] = []
    for run in lost_rows:
        context = run.trigger_context if isinstance(run.trigger_context, dict) else {}
        lost.append(
            {
                "run_id": str(run.id),
                "assignment_id": str(run.assignment_id) if run.assignment_id else None,
                "assignment_name": names.get(run.assignment_id),
                "trigger": context.get("type"),
                "reference": _reference(run),
                "cause": _cause(run, context, LOST_TO_RESTARTS_KEY, OVERLAP_SUPPRESSED_STOP_REASON),
                "ended_at": run.completed_at.isoformat() if run.completed_at else None,
                "trigger_payload": _payload(run),
            }
        )
    return lost


async def rerun(db: Any, run_id: str) -> str | None:
    """Replay lost run *run_id* once with its trigger payload; the new run's id, or ``None`` when it is not
    lost (already re-run, never lost) or its assignment or agent no longer runs. Flushes; the caller commits."""
    import uuid

    from app.models.assignment import AssignmentRun
    from app.services.assignment_engine import rerun_lost_run

    try:
        run = await db.get(AssignmentRun, uuid.UUID(str(run_id)))
    except ValueError:
        return None
    if run is None:
        return None
    return await rerun_lost_run(db, run)


__all__ = ["LOOKBACK_SECONDS", "LOST_SAMPLES", "lost_runs", "rerun"]
