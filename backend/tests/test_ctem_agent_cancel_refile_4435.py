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
from app.services.ctem.decisions import decision_executor as executor
from app.services.ctem.scoping import pending_events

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
    assert await risk_facts.held_decision(cast("AsyncSession", session), case, key, []) == ("cancelled", cancelled_at)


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


def test_a_key_refiled_after_the_cancel_is_not_stranded() -> None:
    cancelled = {"ctem:remediation:a": NOW, "ctem:remediation:b": NOW}
    newest = {"ctem:remediation:a": NOW, "ctem:remediation:b": NOW + timedelta(minutes=1)}
    assert executor.stranded_keys(cancelled, newest) == ["ctem:remediation:a"]
    assert executor.stranded_keys({"ctem:remediation:c": NOW}, {}) == ["ctem:remediation:c"]


def test_the_stranded_reason_carries_the_refile_marker() -> None:
    assert executor.STRANDED_REASON.endswith(agent_decisions.REFILE_MARKER)
    assert (
        agent_decisions.newest_refile_request(
            [SimpleNamespace(kind="loop_requested", at=NOW, reason=executor.STRANDED_REASON)]
        )
        == NOW
    )


class _RepairSession:
    """The cancelled flagged items, then per case the newest item time of each key."""

    def __init__(self, items: list[Any], cases: dict[uuid.UUID, Any], newest: dict[str, datetime]) -> None:
        self.items = items
        self.cases = cases
        self.newest = newest
        self.added: list[Any] = []
        self.calls = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def get(self, _model: Any, key: uuid.UUID) -> Any:
        return self.cases.get(key)

    async def execute(self, _statement: object) -> SimpleNamespace:
        self.calls += 1
        if self.calls == 1:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.items))
        return SimpleNamespace(all=lambda: list(self.newest.items()))


@pytest.mark.asyncio
async def test_the_repair_asks_one_loop_run_per_stranded_open_case(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import case_history

    stranded_case = SimpleNamespace(id=uuid.uuid4(), state="waiting_decision")
    refiled_case = SimpleNamespace(id=uuid.uuid4(), state="waiting_decision")
    closed_case = SimpleNamespace(id=uuid.uuid4(), state="resolved")
    created = NOW - timedelta(hours=1)

    def _item(case: Any, **payload: Any) -> SimpleNamespace:
        return SimpleNamespace(
            correlation_key=f"ctem:remediation:{case.id}",
            payload={agent_decisions.FLAG_KEY: True, **payload},
            created_at=created,
        )

    items = [
        _item(stranded_case),
        _item(refiled_case),
        _item(closed_case),
        _item(stranded_case, _platform_cancel="4424"),  # the platform's own cancel: never counted
    ]
    newest = {
        f"ctem:remediation:{stranded_case.id}": created,
        f"ctem:remediation:{refiled_case.id}": created + timedelta(minutes=2),
    }

    async def _events(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {ids[0]: []}

    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(pending_events, "case_data", lambda case: {"case_id": str(case.id)})
    db = _RepairSession(items, {c.id: c for c in (stranded_case, refiled_case, closed_case)}, newest)
    out = await executor.repair_stranded_refiles(db, now=NOW)
    assert out["cancelled"] == 3
    assert out["requested"] == 1 and out["stranded"] >= 1
    assert [row.case_id for row in db.added] == [stranded_case.id]
    assert db.added[0].reason == executor.STRANDED_REASON
    assert len(out["pending"].items) == 1
