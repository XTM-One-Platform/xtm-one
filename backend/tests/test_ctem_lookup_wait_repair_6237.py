# SPDX-License-Identifier: Apache-2.0

"""#6237 / #6236 (b): the signals a build before #6237 gave up on go back to New and into the retry lane at upgrade."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.repairs import lookup_wait_repair as repair
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 19, 5, 0, tzinfo=UTC)


def test_an_exhausted_row_is_requeued_new_waiting_for_opencti_and_due_now() -> None:
    exhausted = {
        "outcome": "to_validate",
        "reason_code": "subject_unresolved",
        "incomplete": True,
        "lookup_attempts": 144,
        "lookup_retry": "exhausted",
        "decided_at": "2026-12-18T04:24:00+00:00",
        "reconcile": {"cve_lookup": "OpenCTI did not answer", "threat_lookup": "not needed", "assets": []},
    }
    record = repair.requeued(exhausted, NOW)
    assert record["waiting_for"] == store.WAITING_FOR_OPENCTI and record["incomplete"] is True
    assert "reason_code" not in record and "outcome" not in record and "lookup_retry" not in record
    assert record["lookup_attempts"] == 1 and record["retry_at"] == NOW.isoformat()
    assert record["waiting_since"] == "2026-12-18T04:24:00+00:00"
    assert record["reconcile"]["cve_lookup"] == "OpenCTI did not answer"


def test_the_selection_takes_incomplete_exhausted_and_older_failures_only() -> None:
    sql = str(
        repair.select(repair.CtemSignal)
        .where(repair._waiting_clause())
        .compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "to_validate" in sql
    for key in ("incomplete", "lookup_retry", "exhausted", "subject_unresolved", "OpenCTI did not answer"):
        assert key in sql, key


@pytest.mark.asyncio
async def test_every_waiting_row_moves_batch_by_batch_and_the_count_is_answered() -> None:
    rows = [
        SimpleNamespace(
            state="to_validate", decision={"incomplete": True, "lookup_retry": "exhausted"}, gate_attempted_at=None
        )
        for _ in range(7)
    ]

    class _Result:
        def __init__(self, picked: list[Any]) -> None:
            self.picked = picked

        def scalars(self) -> Any:
            return iter(self.picked)

    class _Db:
        commits = 0

        async def execute(self, statement: Any) -> _Result:
            limit = statement._limit_clause.value
            return _Result([r for r in rows if r.state == "to_validate"][:limit])

        async def commit(self) -> None:
            self.commits += 1

    db = _Db()
    moved = await repair.requeue_waiting(db, now=NOW, batch=3)  # type: ignore[arg-type]
    assert moved == 7 and db.commits == 3
    assert all(r.state == "new" and r.decision["waiting_for"] == store.WAITING_FOR_OPENCTI for r in rows)
    # Due at once on the new-signal recheck clock.
    assert all(r.gate_attempted_at == NOW - store.UNDECIDED_GRACE for r in rows)


def test_the_repair_runs_at_upgrade() -> None:
    from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs

    assert "ctem-lookup-wait-repair" in [name for name, _ in ctem_upgrade_repairs._repairs()]
