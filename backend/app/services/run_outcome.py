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

"""What a run's end says about its agent, and a member's health verdict.

One rule, read by every surface that judges an agent from its runs: the fleet
Members panel badge (``GET /fleets/{id}/health``), the fleet activity feed
(``GET /fleets/{id}/activity``) and the run list (``AssignmentRunDetailResponse
.outcome``). A surface never re-spells it.

* :func:`run_outcome` classifies one run: ``ok`` (completed), ``incomplete``
  (completed, but a limit of the platform stopped it before its work was done:
  :data:`INCOMPLETE_STOP_REASONS`, #7330), ``failed`` (the agent's own work
  failed), ``interrupted`` (the platform ended it: a rollout cut, the stale-run
  cleanup after a restart, a consult cancelled with its caller, a run abandoned
  with its worker), ``active`` (not ended) or ``other`` (cancelled, skipped,
  dismissed...). An interrupted run keeps its ``failed`` status and an
  incomplete one its ``completed`` status, and both stay listed: only the
  verdict leaves them out. A run whose whole result was stored before the limit
  (``AssignmentRun.result_delivered``) is ``ok``.
* :func:`member_verdict` judges a member over its recent runs: it is failing
  when the latest of its recent ended runs that was neither interrupted nor
  incomplete failed. A failure followed by a success clears it; interruptions
  and incomplete runs alone never make it fail. The counts it returns are what
  the badge's tooltip says.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: ``run_outcome`` values.
OUTCOME_OK = "ok"
OUTCOME_INCOMPLETE = "incomplete"
OUTCOME_FAILED = "failed"
OUTCOME_INTERRUPTED = "interrupted"
OUTCOME_ACTIVE = "active"
OUTCOME_OTHER = "other"

#: The ``AssignmentRun.stop_reason`` of a completed run a limit of the platform stopped before its work
#: was done: ``agent_loop.UNFINISHED_STOP_REASONS`` without the two that judge the answer itself
#: (``schema_violation``, ``output_invalid``). ``tests/test_run_outcome.py`` holds the two sets together.
INCOMPLETE_STOP_REASONS: Final[frozenset[str]] = frozenset(
    {"max_iterations", "deadline", "budget_exhausted", "degenerate_repetition", "timeout", "waiting_on_tasks"}
)

#: How far back a run counts in a member's verdict.
HEALTH_WINDOW = timedelta(hours=24)
#: How many of a member's latest runs the verdict reads.
HEALTH_RECENT_RUNS = 10


def run_outcome(
    status: str | None,
    interrupted: bool | None,
    stop_reason: str | None = None,
    result_delivered: bool | None = False,
) -> str:
    """What one run's end says about its agent (see the module docstring).

    *interrupted* is the row's own column (``AssignmentRun.interrupted``,
    ``AgentDelegation.interrupted``), written with its error; *stop_reason* and
    *result_delivered* are the run's own columns too (a delegation has neither).
    """
    from app.services.assignment_engine import ACTIVE_RUN_STATUSES

    if status == "completed":
        if stop_reason in INCOMPLETE_STOP_REASONS and not result_delivered:
            return OUTCOME_INCOMPLETE
        return OUTCOME_OK
    if status == "failed":
        return OUTCOME_INTERRUPTED if interrupted else OUTCOME_FAILED
    if status in ACTIVE_RUN_STATUSES or status == "awaiting_human":
        return OUTCOME_ACTIVE
    return OUTCOME_OTHER


def outcome_of(run: Any) -> str:
    """:func:`run_outcome` of an ``AssignmentRun`` row."""
    return run_outcome(run.status, run.interrupted, run.stop_reason, run.result_delivered)


async def mark_result_delivered(db: AsyncSession, run_id: uuid.UUID) -> None:
    """Record that *run_id* stored its whole result: a limit that stops it afterwards leaves it ``ok``.

    Called by the tool that stores the result, in its own transaction (the caller commits).
    """
    from sqlalchemy import update

    from app.models.assignment import AssignmentRun

    await db.execute(update(AssignmentRun).where(AssignmentRun.id == run_id).values(result_delivered=True))


async def mark_item_run_delivered(
    db: AsyncSession, work_item_id: uuid.UUID, run_ids: Sequence[str | uuid.UUID]
) -> None:
    """:func:`mark_result_delivered` for the run of *run_ids* started for *work_item_id*, now done: it did its work."""
    from sqlalchemy import update

    from app.core.utils import safe_uuid
    from app.models.assignment import AssignmentRun

    ids = [rid for rid in (safe_uuid(run_id) for run_id in run_ids) if rid is not None]
    if ids:
        await db.execute(
            update(AssignmentRun)
            .where(
                AssignmentRun.id.in_(ids),
                AssignmentRun.trigger_context["work_item_id"].as_string() == str(work_item_id),
            )
            .values(result_delivered=True)
            .execution_options(synchronize_session=False)
        )


@dataclass(frozen=True)
class RunFact:
    """One run as the verdict reads it."""

    created_at: datetime
    status: str
    interrupted: bool = False
    stop_reason: str | None = None
    result_delivered: bool = False

    @property
    def outcome(self) -> str:
        return run_outcome(self.status, self.interrupted, self.stop_reason, self.result_delivered)


@dataclass(frozen=True)
class MemberVerdict:
    failing: bool
    #: Ended runs of the window neither interrupted nor incomplete (the tooltip's "of the last N").
    recent_runs: int
    #: The failed ones among them.
    recent_failures: int
    #: Interrupted runs of the window.
    recent_interruptions: int
    #: Runs of the window a limit stopped before their work was done.
    recent_incomplete: int
    #: The member's latest run, whatever it is (the row's "Last run").
    last_run_at: datetime | None
    last_run_status: str | None
    last_run_outcome: str | None


def member_verdict(runs: Sequence[RunFact], *, now: datetime | None = None) -> MemberVerdict:
    """A member's verdict from its latest runs, newest first.

    The window is the :data:`HEALTH_RECENT_RUNS` latest runs created in the
    last :data:`HEALTH_WINDOW`. Failing: the newest ended run of the window
    that was neither interrupted nor incomplete failed.
    """
    now = now or datetime.now(UTC)
    latest = runs[0] if runs else None
    window = [r for r in runs[:HEALTH_RECENT_RUNS] if r.created_at >= now - HEALTH_WINDOW]
    outcomes = [r.outcome for r in window]
    judged = [o for o in outcomes if o in (OUTCOME_OK, OUTCOME_FAILED)]
    return MemberVerdict(
        failing=bool(judged) and judged[0] == OUTCOME_FAILED,
        recent_runs=len(judged),
        recent_failures=judged.count(OUTCOME_FAILED),
        recent_interruptions=outcomes.count(OUTCOME_INTERRUPTED),
        recent_incomplete=outcomes.count(OUTCOME_INCOMPLETE),
        last_run_at=latest.created_at if latest else None,
        last_run_status=latest.status if latest else None,
        last_run_outcome=latest.outcome if latest else None,
    )
