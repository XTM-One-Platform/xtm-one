"""A breached case with an armed loop reminder waits on time, whatever the reminder's due time (#6226).

The #5873 bound (a reminder counts as a wait only when due on or before the SLA) protects the case
before its breach. Once the SLA is past, every due time falls after it: the bound made the sweep raise
the case on every re-arm, the loop's own answer to the raise (#6092 kept one raise per due time).
After the breach the reminder is a wait, in the sweep's candidate query and in the stalled run's
start check (``stale_stall``); before it, the #5873 bound and the #6092 raise-once marker stay.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import String
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects import postgresql

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.scoping import pending_events
from tests.test_ctem_case_stall import NOW


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _reminder_clause(sql: str) -> str:
    """The text of the reminder wait: from the timer table to the end of the statement."""
    return sql[sql.index("platform_timers.state") :]


class _Rows(list[Any]):
    def all(self) -> list[Any]:
        return list(self)


class _Session:
    def __init__(self) -> None:
        self.statements: list[object] = []
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def execute(self, statement: object) -> SimpleNamespace:
        self.statements.append(statement)
        return SimpleNamespace(scalars=lambda: _Rows(), all=_Rows().all, one_or_none=lambda: None)


def test_a_reminder_on_a_breached_case_is_a_wait() -> None:
    clause = _reminder_clause(_sql(stall._waits_on_someone(sql_cast(CtemCase.id, String), NOW)))
    # Any due time once the SLA is past (#6226), next to the #5873 bound and the no-SLA case.
    assert "ctem_cases.sla_due_at IS NULL" in clause
    assert "platform_timers.due_at <= ctem_cases.sla_due_at" in clause
    assert "ctem_cases.sla_due_at <= '2026-" in clause


def test_without_a_clock_the_database_clock_decides() -> None:
    clause = _reminder_clause(_sql(stall._waits_on_someone(sql_cast(CtemCase.id, String))))
    assert "ctem_cases.sla_due_at <= now()" in clause


@pytest.mark.asyncio
async def test_the_sweep_reads_the_breach_at_its_own_clock() -> None:
    db = _Session()
    await stall.sweep_stalled(cast("Any", db), events=pending_events.PendingEvents(), now=NOW)
    where, _, _ = _sql(db.statements[0]).partition(" ORDER BY ")
    clause = _reminder_clause(where)
    stamp = NOW.isoformat(sep=" ")
    assert f"ctem_cases.sla_due_at <= '{stamp}'" in clause
    # The #6092 raise-once marker still guards the window before the breach.
    assert "platform_timers.due_at > ctem_cases.sla_due_at" in where


@pytest.mark.asyncio
async def test_the_stalled_run_start_check_follows_the_same_rule() -> None:
    db = _Session()
    later = NOW + timedelta(days=1)
    await stall.stale_stall(cast("Any", db), uuid.uuid4(), now=later)
    clause = _reminder_clause(_sql(db.statements[0]))
    assert f"ctem_cases.sla_due_at <= '{later.isoformat(sep=' ')}'" in clause
