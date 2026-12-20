# SPDX-License-Identifier: Apache-2.0
"""A signal held ``score_missing`` is decided again on schedule once its hold is old enough (#6320).

``missing_score`` ``hold`` keeps a vulnerability signal on the watchlist "for validation" until a
score is read. Nothing else re-read it: the scope rechecks skip that reason, and the OpenCTI update
that scores a CVE sights the vulnerability's signal, never the ``has`` relationship signal keyed on
the CVE. The case sweep now decides those rows again, oldest first, with the same gate.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services import ctem_background_passes as passes
from app.services import ctem_scope_gate_store as store

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


def _sql(clauses: tuple[Any, ...]) -> str:
    from sqlalchemy import and_

    return str(and_(*clauses).compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_selection_is_every_score_missing_vulnerability_hold_older_than_the_cutoff() -> None:
    sql = _sql(store.score_missing_due_filter(NOW - store.SCORE_MISSING_RECHECK_AFTER))
    assert "'watchlist'" in sql
    assert "'score_missing'" in sql
    assert "'code_flaw'" in sql and "'new_vulnerability'" in sql
    assert "updated_at <" in sql and "2026-12-20 04:00:00" in sql
    # Every organization: the scheduled pass is not scoped to one.
    assert "organization_id" not in sql


def test_the_scope_rechecks_still_skip_score_missing() -> None:
    """The fix adds a pass; it does not widen the scope recheck (the decision rules are unchanged)."""
    assert store.SCORE_MISSING_CODE not in store.HELD_BY_SCOPE


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return self._rows


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result(self.rows)


@pytest.mark.asyncio
async def test_recheck_decides_the_selected_rows_again_each_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def decide_again(_db: Any, rows: list[Any], **kw: Any) -> dict[str, int]:
        seen["rows"], seen["kw"] = rows, kw
        return {"confirmed": 1, "watchlist": 1}

    monkeypatch.setattr(store, "_decide_again", decide_again)
    db = _Db(["a", "b"])
    out = await store.recheck_score_missing_due(db, now=NOW, batch=5, deadline=123.0)  # type: ignore[arg-type]
    assert out == {"confirmed": 1, "watchlist": 1}
    assert seen["rows"] == ["a", "b"]
    assert seen["kw"]["isolate"] is True and seen["kw"]["deadline"] == 123.0
    sql = str(db.statements[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "LIMIT 5" in sql and "ORDER BY ctem_signals.updated_at" in sql


@pytest.mark.asyncio
async def test_nothing_held_decides_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def must_not_run(*_a: Any, **_k: Any) -> dict[str, int]:
        raise AssertionError("no row, no decision")

    monkeypatch.setattr(store, "_decide_again", must_not_run)
    assert await store.recheck_score_missing_due(_Db([]), now=NOW) == {}  # type: ignore[arg-type]


def test_the_case_sweep_runs_it_after_the_parked_recheck_on_the_recheck_share() -> None:
    source = inspect.getsource(passes._case_sweep)
    parked = source.index("recheck_parked(")
    rescored = source.index("recheck_score_missing_due(")
    sweep = source.index("ctem_case_loop.sweep(")
    assert parked < rescored < sweep
    assert "recheck_deadline(deadline)" in source[rescored : rescored + 200]
