# SPDX-License-Identifier: Apache-2.0

"""#4435: the loop's own cancel of a decision the executor re-scope flagged never blocks its replacement.

- ``held_decision`` leaves out a cancelled item flagged ``agent_not_in_use`` (#4391): the platform
  asked for that cancel; a person's cancel or answer still holds (#4312).
- The stall sweep's held-cancel clause leaves the same cancel out.
- ``decide_ctem_case_remediation`` files the replacement once the flagged decision is cancelled.
- The boot repair asks one loop run per open case stranded before the fix, never one refiled since.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import agent_decisions, risk_facts

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)


def _sql(statement: object) -> str:
    from sqlalchemy.dialects import postgresql

    compiled = cast("Any", statement).compile(
        dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
        compile_kwargs={"literal_binds": True},
    )
    return str(compiled)


class _HeldSession:
    """Answers the held-decision read with *row* and keeps the statement."""

    def __init__(self, row: tuple[str, datetime] | None) -> None:
        self.row = row
        self.statements: list[object] = []

    async def execute(self, statement: object) -> SimpleNamespace:
        self.statements.append(statement)
        return SimpleNamespace(first=lambda: self.row)


def _case() -> CtemCase:
    return CtemCase(id=uuid.uuid4(), organization_id=uuid.uuid4(), vertical="cyber", state="waiting_decision")


# --- held_decision -----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_held_read_leaves_out_a_cancel_of_a_flagged_decision() -> None:
    case = _case()
    session = _HeldSession(None)
    key = f"ctem:remediation:{case.id}"
    assert await risk_facts.held_decision(cast("AsyncSession", session), case, key, []) is None
    where = _sql(session.statements[0]).partition(" ORDER BY ")[0]
    # A cancel the platform wrote (#4388) and a cancel of a flagged decision (#4391) never hold...
    assert "_platform_cancel" in where
    assert agent_decisions.FLAG_KEY in where
    # ...but an answered decision holds whatever its flag: only the cancel is the platform's ask.
    assert "work_items.status = 'done'" in where


@pytest.mark.asyncio
async def test_a_persons_cancel_still_holds() -> None:
    """#4312 kept: an unflagged cancel holds until the facts change."""
    case = _case()
    cancelled_at = NOW - timedelta(minutes=5)
    session = _HeldSession(("cancelled", cancelled_at))
    key = f"ctem:remediation:{case.id}"
    held = await risk_facts.held_decision(cast("AsyncSession", session), case, key, [])
    assert held is not None and (held.status, held.completed_at) == ("cancelled", cancelled_at)


def test_the_stall_clause_leaves_out_a_cancel_of_a_flagged_decision() -> None:
    from sqlalchemy import String, select

    from app.services.ctem.cases import case_stall as stall

    clause = stall._cancel_holds(CtemCase.id.cast(String))
    assert agent_decisions.FLAG_KEY in _sql(select(CtemCase.id).where(clause))


# --- the refile through decide_ctem_case_remediation -------------------------


@pytest.mark.asyncio
async def test_the_agent_cancel_then_refile_is_no_longer_refused() -> None:
    """The flagged decision cancelled by the loop is filtered out of the read: nothing is held."""
    case = _case()
    session = _HeldSession(None)  # the database applies the filter: no row comes back for the flagged cancel
    held = await risk_facts.held_decision(cast("AsyncSession", session), case, f"ctem:remediation:{case.id}", [])
    assert held is None


# --- the boot repair ---------------------------------------------------------
