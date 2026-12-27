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

* :func:`run_outcome` classifies one run: ``ok`` (completed), ``failed`` (the
  agent's own work failed), ``interrupted`` (the platform ended it: a rollout
  cut, the stale-run cleanup after a restart, a consult cancelled with its
  caller, a run abandoned with its worker), ``active`` (not ended) or ``other``
  (cancelled, skipped, dismissed...). An interrupted run keeps its ``failed``
  status and stays listed: only the verdict leaves it out.
* :func:`member_verdict` judges a member over its recent runs: it is failing
  when the latest of its recent ended runs that was not interrupted failed. A
  failure followed by a success clears it; interruptions alone never make it
  fail. The counts it returns are what the badge's tooltip says.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

#: ``run_outcome`` values.
OUTCOME_OK = "ok"
OUTCOME_FAILED = "failed"
OUTCOME_INTERRUPTED = "interrupted"
OUTCOME_ACTIVE = "active"
OUTCOME_OTHER = "other"

#: How far back a run counts in a member's verdict.
HEALTH_WINDOW = timedelta(hours=24)
#: How many of a member's latest runs the verdict reads.
HEALTH_RECENT_RUNS = 10


def run_outcome(status: str | None, interrupted: bool | None) -> str:
    """What one run's end says about its agent (see the module docstring).

    *interrupted* is the row's own column (``AssignmentRun.interrupted``,
    ``AgentDelegation.interrupted``), written with its error.
    """
    from app.services.assignment_engine import ACTIVE_RUN_STATUSES

    if status == "completed":
        return OUTCOME_OK
    if status == "failed":
        return OUTCOME_INTERRUPTED if interrupted else OUTCOME_FAILED
    if status in ACTIVE_RUN_STATUSES or status == "awaiting_human":
        return OUTCOME_ACTIVE
    return OUTCOME_OTHER


@dataclass(frozen=True)
class RunFact:
    """One run as the verdict reads it."""

    created_at: datetime
    status: str
    interrupted: bool = False


@dataclass(frozen=True)
class MemberVerdict:
    failing: bool
    #: Ended runs of the window that were not interrupted (the tooltip's "of the last N").
    recent_runs: int
    #: The failed ones among them.
    recent_failures: int
    #: Interrupted runs of the window.
    recent_interruptions: int
    #: The member's latest run, whatever it is (the row's "Last run").
    last_run_at: datetime | None
    last_run_status: str | None
    last_run_outcome: str | None


def member_verdict(runs: Sequence[RunFact], *, now: datetime | None = None) -> MemberVerdict:
    """A member's verdict from its latest runs, newest first.

    The window is the :data:`HEALTH_RECENT_RUNS` latest runs created in the
    last :data:`HEALTH_WINDOW`. Failing: the newest ended run of the window
    that was not interrupted failed.
    """
    now = now or datetime.now(UTC)
    latest = runs[0] if runs else None
    window = [r for r in runs[:HEALTH_RECENT_RUNS] if r.created_at >= now - HEALTH_WINDOW]
    outcomes = [run_outcome(r.status, r.interrupted) for r in window]
    judged = [o for o in outcomes if o in (OUTCOME_OK, OUTCOME_FAILED)]
    return MemberVerdict(
        failing=bool(judged) and judged[0] == OUTCOME_FAILED,
        recent_runs=len(judged),
        recent_failures=judged.count(OUTCOME_FAILED),
        recent_interruptions=outcomes.count(OUTCOME_INTERRUPTED),
        last_run_at=latest.created_at if latest else None,
        last_run_status=latest.status if latest else None,
        last_run_outcome=run_outcome(latest.status, latest.interrupted) if latest else None,
    )
