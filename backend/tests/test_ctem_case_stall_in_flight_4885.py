"""The stall guard never raises a case a loop run is still working (#4885).

1. ``sweep_stalled`` excludes, from both branches and before the batch limit, a case with a queued
   or working loop run (ordered by the case id or a ``ctem:`` key of the case, or a platform event
   about it) or a pending background task such a run spawned; only runs of the stall window count.
2. A ``validating`` case keeps the grace of #4853 and the once-per-window guarantee of #4802/#4879.
3. A ``ctem_case.stalled`` run re-checks the stall at start (``stale_stall``): a case that gained a
   gate, a reminder, a re-test item, another loop run or a newer event is skipped at zero tokens.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import String
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects import postgresql

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_run_start as run_start
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.scoping import pending_events
from tests.test_ctem_case_stall import _case, _session

NOW = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)


def _compiled(clause: Any) -> tuple[str, list[Any]]:
    compiled = clause.compile(dialect=cast(Any, postgresql).dialect())
    return str(compiled), list(compiled.params.values())


# ── 1. in-flight work keeps a case out of the sweep ──


@pytest.mark.asyncio
async def test_the_sweep_excludes_a_case_with_a_loop_run_or_background_task_before_the_limit() -> None:
    db, session = _session([])
    await stall.sweep_stalled(session, events=pending_events.PendingEvents(), now=NOW)
    sql, params = _compiled(cast(Any, db.statements[0]))
    where, _, tail = sql.partition(" ORDER BY ")
    assert "assignment_runs" in where and "orchestration_executions" in where
    assert "LIMIT" in tail and "LIMIT" not in where
    # Queued and working runs count; a finished one never holds a case.
    for status in ("pending", "delayed", "running", "awaiting_human", "queued"):
        assert status in str(params)
    assert "completed" not in [str(p) for p in params]
    assert stall.BACKGROUND_TASK_ADAPTER in params


def test_a_run_of_the_case_is_read_from_its_ordering_key_or_its_event() -> None:
    sql, params = _compiled(stall._in_flight(sql_cast(CtemCase.id, String), NOW - timedelta(hours=6)))
    # Ordering key == case id (case listener), LIKE 'ctem:%' || case id (gate-answered), object_id (split batch).
    assert "trigger_context ->>" in sql
    assert {"ordering_key", "object_id", "object_type", "ctem:%", "ctem_case"} <= {str(p) for p in params}
    # Only the runs of the stall window count, so a crashed run row never holds a case for good.
    assert "assignment_runs_1.created_at >" in sql
    # One bound for a working run and for the run of a live background task (#7226).
    assert params.count(NOW - timedelta(hours=6)) == 1
    assert "parent_run_id" in params


def test_a_reminder_run_of_the_case_is_read_from_its_timer_key() -> None:
    """#6505: the reminder listener orders its runs by the timer's key, the prefix the loop arms."""
    from app.agents.builtin_agents import CTEM_LOOP_REMINDER_PREFIX

    _, params = _compiled(stall._in_flight(sql_cast(CtemCase.id, String), NOW - timedelta(hours=6)))
    # Once: a working run and the run of a live background task are one condition (#7226).
    assert params.count(CTEM_LOOP_REMINDER_PREFIX) == 1


def test_the_asking_run_is_left_out_of_its_own_check() -> None:
    me = uuid.uuid4()
    sql, params = _compiled(stall._in_flight(sql_cast(CtemCase.id, String), NOW, exclude_run=me))
    assert "assignment_runs_1.id !=" in sql and me in params


def _raises(case: Any, cutoff: datetime, *, busy: bool, retest_open: bool = False, raised_since: bool = False) -> bool:
    """The candidate rule of ``sweep_stalled`` on one validating case, evaluated in Python."""
    retest_less = case.state == "validating" and case.state_since <= cutoff and not retest_open and not raised_since
    return retest_less and not busy


def test_the_acceptance_rules_of_the_validating_branch() -> None:
    cutoff = NOW - timedelta(hours=stall.stall_hours())
    fresh = SimpleNamespace(state="validating", state_since=NOW - timedelta(minutes=7))
    old = SimpleNamespace(state="validating", state_since=cutoff - timedelta(minutes=1))
    # 7 minutes into validating: not raised (grace of #4853).
    assert not _raises(fresh, cutoff, busy=False)
    # Grace + 1 minute: raised once, then held by its own stalled event in the window.
    assert _raises(old, cutoff, busy=False)
    assert not _raises(old, cutoff, busy=False, raised_since=True)
    # A running loop run (or its pending background task): not raised; once it ends, raised.
    assert not _raises(old, cutoff, busy=True)
    assert _raises(old, cutoff, busy=False)


@pytest.mark.asyncio
async def test_a_validating_case_with_no_event_is_still_raised_after_the_grace() -> None:
    """#4879: the stall is the only wake-up of a case whose validation finished with no event."""
    case = _case(state="validating", state_since=NOW - timedelta(days=1), updated_at=NOW - timedelta(days=1))
    db, session = _session([case])
    assert await stall.sweep_stalled(session, events=pending_events.PendingEvents(), now=NOW) == 1
    assert "no open re-test item" in (cast(Any, db.added[0]).reason or "")


# ── 2. the stalled run re-checks the stall at start ──


class _Row:
    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self.row = row
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        return SimpleNamespace(one_or_none=lambda: self.row)


@pytest.mark.parametrize(
    ("row", "why"),
    [
        (("validating", False, False, False, False), None),
        (("resolved", False, False, False, False), "it was closed (status: resolved)"),
        (("accepted_risk", False, False, False, False), "status: accepted risk"),
        (("validating", True, False, False, False), "gate or a reminder"),
        (("validating", False, True, False, False), "re-test is already open"),
        (("validating", False, False, True, False), "another loop run"),
        (("analyzing", False, False, False, True), "changed after it was flagged as stalled"),
    ],
)
@pytest.mark.asyncio
async def test_stale_stall_names_why_the_stall_no_longer_holds(row: tuple[Any, ...], why: str | None) -> None:
    db = _Row(row)
    found = await stall.stale_stall(cast(Any, db), uuid.uuid4(), now=NOW)
    if why is None:
        assert found is None
    else:
        assert found is not None and why in found
    sql, _ = _compiled(db.statements[0])
    assert "work_items" in sql and "platform_timers" in sql and "assignment_runs" in sql
    # A case event newer than its newest stalled event.
    assert "max(" in sql and "ctem_case_events" in sql


@pytest.mark.asyncio
async def test_a_case_gone_lets_the_other_start_checks_decide() -> None:
    assert await stall.stale_stall(cast(Any, _Row(None)), uuid.uuid4(), now=NOW) is None


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from app.services import assignment_engine as engine

    seen: list[str] = []

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _publish(_user: str, _run: str, status: str, *_a: Any, **_k: Any) -> None:
        seen.append(status)

    monkeypatch.setattr(engine, "ensure_single_writer", _noop)
    monkeypatch.setattr(engine, "_release_run_work_item", _noop)
    monkeypatch.setattr(engine, "_publish_run_status", _publish)
    return seen


class _Session(_Row):
    committed = False

    async def commit(self) -> None:
        self.committed = True


def _stalled_run(case_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        trigger_context={
            "type": "platform_event",
            "event": "ctem_case.stalled",
            "object_type": "ctem_case",
            "object_id": str(case_id),
        },
        status="running",
        error=None,
        result_summary=None,
        total_input_tokens=None,
        total_output_tokens=None,
        started_at=None,
        completed_at=None,
        is_company_managed=False,
    )


async def _start(session: _Session, run: SimpleNamespace) -> bool:
    from app.services import assignment_engine as engine

    return await engine._skip_by_case_start(
        cast(Any, session),
        run=cast(Any, run),
        agent=SimpleNamespace(),
        assignment=cast(Any, SimpleNamespace(name="Case opened or reopened")),
    )


@pytest.mark.asyncio
async def test_a_stalled_event_delivered_after_a_gate_opened_starts_no_loop_run(published: list[str]) -> None:
    case_id = uuid.uuid4()
    run = _stalled_run(case_id)
    session = _Session(("validating", True, False, False, False))
    assert await _start(session, run)
    assert session.committed and published == ["skipped"]
    assert (run.status, run.error, run.total_input_tokens, run.total_output_tokens) == (
        "skipped",
        run_start.STALL_GONE,
        0,
        0,
    )
    # Plain words for a person (#5708): no double negative, no case id; the code stays in error.
    assert run.result_summary == (
        "Skipped: the case no longer needs this run, it already waits on a gate or a reminder. No model call."
    )
    assert str(case_id) not in run.result_summary
    # The run asking is left out of the in-flight check of its own case.
    _, params = _compiled(session.statements[0])
    assert run.id in params


@pytest.mark.asyncio
async def test_a_stall_that_still_holds_runs_the_loop(published: list[str]) -> None:
    run = _stalled_run(uuid.uuid4())
    session = _Session(("validating", False, False, False, False))
    assert not await _start(session, run)
    assert run.status == "running" and not session.committed and published == []


def test_only_the_stalled_event_is_re_checked() -> None:
    assert frozenset({"ctem_case.stalled"}) == run_start.STALL_CHECKED_EVENTS
    assert stall.CASE_STALLED in run_start.STALL_CHECKED_EVENTS
    assert not run_start.STALL_CHECKED_EVENTS & run_start.CHECKED_EVENTS
