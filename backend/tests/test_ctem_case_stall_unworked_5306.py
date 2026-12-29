# SPDX-License-Identifier: Apache-2.0

"""A case no loop run worked for one window is raised stalled whatever its activity (#5306).

The reported shape: the loop run of an analyzing case ended at 07:23 after its validation card was refused,
filing no gate and arming no reminder; signals kept joining the case, so the idle branch (no case event in
the window) never selected it and nothing woke it for about 9 hours.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import String
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects import postgresql

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.scoping import pending_events
from tests.test_ctem_case_stall import _case, _session

NOW = datetime(2026, 12, 12, 13, 30, tzinfo=UTC)


def _compiled(clause: Any) -> tuple[str, list[Any]]:
    compiled = clause.compile(dialect=cast(Any, postgresql).dialect())
    return str(compiled), list(compiled.params.values())


def test_the_branch_reads_the_loop_runs_of_the_window_and_the_state_age() -> None:
    cutoff = NOW - timedelta(hours=stall.stall_hours())
    sql, params = _compiled(stall._unworked_since(sql_cast(CtemCase.id, String), cutoff))
    assert "assignment_runs" in sql and "ctem_cases.state_since <=" in sql
    assert "ctem_case_events" in sql and stall.STALLED in params
    # Any run of the case in the window counts, finished or not: a case a run just worked is not raised.
    assert "status" not in sql
    assert params.count(cutoff) == 3


@pytest.mark.asyncio
async def test_the_sweep_offers_the_branch_beside_the_idle_and_validating_ones() -> None:
    db, session = _session([])
    await stall.sweep_stalled(session, events=pending_events.PendingEvents(), now=NOW)
    sql, _ = _compiled(cast(Any, db.statements[0]))
    where, _, _ = sql.partition(" ORDER BY ")
    # The idle branch, the validating branch and the unworked branch, under the gate and in-flight exclusions.
    assert where.count("assignment_runs") >= 2
    assert "LIMIT" not in where


def _raises(case: Any, cutoff: datetime, *, last_run_at: datetime | None, raised_since: bool = False) -> bool:
    """The rule of ``_unworked_since`` on one open case waiting on nobody, evaluated in Python."""
    worked = last_run_at is not None and last_run_at > cutoff
    return case.state_since <= cutoff and not worked and not raised_since


def test_the_reported_case_is_raised_one_window_after_its_last_loop_run() -> None:
    case = SimpleNamespace(state="analyzing", state_since=datetime(2026, 12, 12, 7, 11, tzinfo=UTC))
    last_run = datetime(2026, 12, 12, 7, 21, tzinfo=UTC)
    # 13:00: the run is inside the window, not raised.
    early = datetime(2026, 12, 12, 13, 0, tzinfo=UTC) - timedelta(hours=stall.stall_hours())
    assert not _raises(case, early, last_run_at=last_run)
    # 13:30: one window after the run, raised once, then held by its own stalled event.
    cutoff = NOW - timedelta(hours=stall.stall_hours())
    assert _raises(case, cutoff, last_run_at=last_run)
    assert not _raises(case, cutoff, last_run_at=last_run, raised_since=True)


def test_a_case_new_to_its_state_waits_one_window() -> None:
    cutoff = NOW - timedelta(hours=stall.stall_hours())
    fresh = SimpleNamespace(state="analyzing", state_since=NOW - timedelta(minutes=30))
    assert not _raises(fresh, cutoff, last_run_at=None)


@pytest.mark.asyncio
async def test_a_selected_case_gets_one_stalled_event() -> None:
    case = _case(updated_at=NOW - timedelta(minutes=5), state_since=NOW - timedelta(hours=7))
    db, session = _session([case])
    events = pending_events.PendingEvents()
    assert await stall.sweep_stalled(session, events=events, now=NOW) == 1
    assert [getattr(row, "kind", None) for row in db.added] == [stall.STALLED]
