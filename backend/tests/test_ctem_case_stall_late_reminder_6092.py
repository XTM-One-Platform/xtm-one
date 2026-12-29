"""A breached case with a loop reminder past its SLA is raised once, in facts (#6092).

``sweep_stalled`` keeps the #5873 rule (a reminder due after the SLA is no wait), but:

1. the reason names the armed reminder's due time and the SLA instead of "no armed reminder";
2. the ``stalled`` event records the pair (``late_reminder_marker``), and the candidate query
   excludes a case whose newest raise already names the same armed reminder past the same SLA,
   so the next window raises it again only when the reminder is re-armed, the SLA moves or the
   reminder comes due.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.scoping import pending_events
from tests.test_ctem_case_stall import NOW, _case

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class _Rows(list[Any]):
    def all(self) -> list[Any]:
        return list(self)


class _Session:
    """First read: the candidates; second read: the armed reminder rows ``(key, due_at, payload)``."""

    def __init__(self, candidates: list[Any], timers: list[tuple[Any, ...]]) -> None:
        self.reads = [_Rows(candidates), _Rows(timers)]
        self.added: list[object] = []
        self.statements: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def execute(self, statement: object) -> SimpleNamespace:
        self.statements.append(statement)
        rows = self.reads.pop(0) if self.reads else _Rows()
        return SimpleNamespace(scalars=lambda: rows, all=rows.all)


async def _sweep(case: Any, timers: list[tuple[Any, ...]]) -> CtemCaseEvent:
    db = _Session([case], timers)
    assert await stall.sweep_stalled(cast("AsyncSession", db), events=pending_events.PendingEvents(), now=NOW) == 1
    [event] = [row for row in db.added if isinstance(row, CtemCaseEvent)]
    return event


@pytest.mark.asyncio
async def test_a_reminder_past_the_sla_is_named_in_the_reason_and_recorded() -> None:
    case = _case()
    due = case.sla_due_at + timedelta(days=5)
    event = await _sweep(case, [(f"ctem-loop-reminder:{case.id}", due, {})])
    reason = event.reason or ""
    assert "no armed reminder" not in reason
    assert f"loop reminder armed for {due.isoformat()}" in reason
    assert f"falls after the SLA {case.sla_due_at.isoformat()}" in reason
    assert event.from_value == stall.late_reminder_marker(due, case.sla_due_at)
    assert event.to_value == stall.NOBODY


@pytest.mark.asyncio
async def test_a_case_with_no_armed_reminder_keeps_the_reason() -> None:
    event = await _sweep(_case(), [])
    assert "no open gate, no armed reminder" in (event.reason or "")
    assert event.from_value is None


@pytest.mark.asyncio
async def test_a_validating_case_keeps_the_retest_clause() -> None:
    case = _case(state="validating")
    due = case.sla_due_at + timedelta(days=1)
    event = await _sweep(case, [(f"ctem-loop-reminder:{case.id}", due, {})])
    assert (event.reason or "").endswith(", no open re-test item")


@pytest.mark.asyncio
async def test_a_case_with_no_sla_reads_no_reminder() -> None:
    db = _Session([_case(sla_due_at=None, sla_breached_at=None)], [])
    await stall.sweep_stalled(cast("AsyncSession", db), events=pending_events.PendingEvents(), now=NOW)
    assert len(db.statements) == 1


def test_the_marker_changes_with_the_reminder_and_the_sla() -> None:
    sla = NOW
    due = NOW + timedelta(days=5)
    marker = stall.late_reminder_marker(due, sla)
    assert marker == f"late reminder {int(due.timestamp())} sla {int(sla.timestamp())}"
    assert stall.late_reminder_marker(due + timedelta(hours=1), sla) != marker
    assert stall.late_reminder_marker(due, sla + timedelta(hours=1)) != marker
    # A naive datetime reads as UTC, like the rest of the case reads.
    assert stall.late_reminder_marker(due.replace(tzinfo=None), sla.replace(tzinfo=None)) == marker


@pytest.mark.asyncio
async def test_the_candidate_query_skips_a_case_already_raised_over_the_same_late_reminder() -> None:
    from sqlalchemy.dialects import postgresql

    db = _Session([], [])
    await stall.sweep_stalled(cast("AsyncSession", db), events=pending_events.PendingEvents(), now=NOW)
    sql = str(cast("Any", db.statements[0]).compile(dialect=postgresql.dialect()))
    where, _, tail = sql.partition(" ORDER BY ")
    # The exclusion sits in the WHERE clause, before the batch limit: the marker built from the
    # timer's due time and the case's SLA, compared with the stalled event's from_value.
    assert "ctem_case_events.from_value = " in where
    assert "EXTRACT(epoch FROM platform_timers.due_at)" in where
    assert "EXTRACT(epoch FROM ctem_cases.sla_due_at)" in where
    assert "platform_timers.due_at > ctem_cases.sla_due_at" in where
    assert "LIMIT" in tail and "LIMIT" not in where
