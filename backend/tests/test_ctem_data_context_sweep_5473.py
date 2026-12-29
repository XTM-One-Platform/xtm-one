# SPDX-License-Identifier: Apache-2.0

"""The data context is read by the platform (#5473): the case sweep suggests, as the owner, for the
open cryptography migration cases; an owner with no source records nothing; each source is read once."""

import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import data_context_loop as loop
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import data_context as dc

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


class _Db:
    def __init__(self, cases: list[Any]) -> None:
        self.cases = cases
        self.added: list[Any] = []
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.cases)))

    def add(self, row: Any) -> None:
        self.added.append(row)


class _Provider:
    name = "datasec"

    def __init__(self) -> None:
        self.reads = 0

    async def read(self, *, limit: int = 500) -> dc.DataContextRead:
        self.reads += 1
        return dc.DataContextRead(
            provider="datasec",
            stores=[
                dc.DataStore(id="st", name="payroll", qualified_name="mssql://hr-db01.corp.example/p", label_ids=("s",))
            ],
            labels={"s": dc.DataLabel(id="s", name="Highly Confidential", kind="sensitivity")},
        )


ASSETS = [
    dc.InventoryAsset(id="a", name="hr-db01", group_ids=("g-hr",), identifiers={"fqdn": ["hr-db01.corp.example"]})
]


def _case(owner: uuid.UUID | None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind=loop.APPLIES_TO,
        owner_user_id=owner,
        risk_scenario_ids=[],
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"providers": {}, "asked": []}

    async def providers_for(_db: Any, user_id: str) -> list[Any]:
        state["asked"].append(user_id)
        return state["providers"].get(user_id, [])

    async def inventory(_db: Any, _org: Any) -> list[dc.InventoryAsset]:
        return ASSETS

    async def names(_db: Any, ids: Any) -> dict[str, str]:
        return {g: f"name of {g}" for g in ids}

    monkeypatch.setattr(loop, "providers_for", providers_for)
    monkeypatch.setattr(loop, "inventory_for", inventory)
    monkeypatch.setattr(loop, "group_names", names)
    return state


async def test_the_sweep_suggests_as_the_owner_and_reads_each_source_once(world: dict[str, Any]) -> None:
    owner = uuid.uuid4()
    provider = _Provider()
    world["providers"][str(owner)] = [provider]
    db = _Db([_case(owner), _case(owner)])
    assert await loop.sweep(db, now=NOW) == 2  # type: ignore[arg-type]
    # One list of sources per owner, one read of each source for all their cases.
    assert world["asked"] == [str(owner)] and provider.reads == 1
    assert [(e.kind, e.to_value, e.actor) for e in db.added] == [("data_context", "suggested", SYSTEM_ACTOR)] * 2


async def test_an_owner_with_no_source_records_nothing(world: dict[str, Any]) -> None:
    db = _Db([_case(uuid.uuid4())])
    assert await loop.sweep(db, now=NOW) == 0  # type: ignore[arg-type]
    assert db.added == []


async def test_the_sweep_stops_at_its_batch_and_its_deadline(world: dict[str, Any]) -> None:
    owner = uuid.uuid4()
    world["providers"][str(owner)] = [_Provider()]
    db = _Db([_case(owner) for _ in range(5)])
    assert await loop.sweep(db, now=NOW, batch=2) == 2  # type: ignore[arg-type]
    late = _Db([_case(owner)])
    assert await loop.sweep(late, now=NOW, deadline=time.monotonic() - 1) == 0  # type: ignore[arg-type]
    assert late.added == []


async def test_the_selection_skips_confirmed_demo_and_unowned_cases_and_reads_old_reads_again(
    world: dict[str, Any],
) -> None:
    db = _Db([])
    await loop.sweep(db, vertical="cyber", now=NOW)  # type: ignore[arg-type]
    (statement,) = db.statements
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "migrate_cryptography" in sql and "'confirmed'" in sql and "owner_user_id IS NOT NULL" in sql
    assert "ctem_cases.demo IS false" in sql or "ctem_cases.demo = false" in sql
    assert "'cyber'" in sql


async def test_a_failing_pass_never_stops_the_case_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("source down")

    monkeypatch.setattr(loop, "sweep", broken)
    assert await case_sweep._sweep_data_context(_Db([]), vertical="cyber", now=NOW, deadline=None) == 0  # type: ignore[arg-type]


def test_the_data_context_is_a_step_of_the_case_sweep() -> None:
    assert "data context" in case_sweep.SWEEP_STEPS
