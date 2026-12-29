# SPDX-License-Identifier: Apache-2.0

"""The signal inbox claim gives the other kinds a lane behind a bulk backlog (#4973).

On a production-sized instance about 290k OpenCTI relationship creates (an NVD import) held the
inbox while OpenAEV deliveries (simulation finished, findings, atomic tests) waited about 10 h:
past the fresh window they competed only by age with every older OpenCTI create. The claim now
reserves a share of each batch (at least one row) to the deliveries that are not OpenCTI creates,
oldest first, on a partial index of that predicate; the share they leave unused goes back to the
backlog. No DB: the statements are compiled and read.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from sqlalchemy.dialects import postgresql

from app.models.ctem_signal_inbox import OTHER_KINDS_WHERE, CtemSignalInbox
from app.services.ctem.signals import signal_inbox as inbox


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


class _Session:
    """Answers each SELECT with the next list of rows; records every statement."""

    def __init__(self, answers: list[list[Any]]) -> None:
        self.answers = list(answers)
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        rows = self.answers.pop(0) if type(statement).__name__.lower() == "select" and self.answers else []
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows), rowcount=len(rows))


def _row(row_id: Any) -> Any:
    return SimpleNamespace(id=row_id, attempts=0, created_at=row_id)


def _selects(db: _Session) -> list[Any]:
    return [s for s in db.statements if type(s).__name__.lower() == "select"]


async def test_the_other_kinds_lane_reads_oldest_first_between_the_fresh_lane_and_the_backlog() -> None:
    db = _Session([[_row("fresh")], [_row("openaev")], [], [_row("bulk")]])
    rows = await inbox.claim(db, 200)
    assert [row.id for row in rows] == ["fresh", "openaev", "bulk"]
    other = _sql(_selects(db)[1])
    assert OTHER_KINDS_WHERE in other
    assert "ORDER BY ctem_signal_inbox.attempts, ctem_signal_inbox.created_at" in other
    assert "FOR UPDATE SKIP LOCKED" in other
    assert "dead_lettered_at IS NULL" in other and "claimed_until IS NULL OR" in other
    assert "NOT IN" in other
    assert _selects(db)[1]._limit_clause.value == int(200 * inbox.OTHER_SHARE)
    # The backlog takes what the lanes left (#5235: the retry lane is empty here): nothing of the batch is lost.
    assert _selects(db)[3]._limit_clause.value == 200 - 2


async def test_the_other_kinds_lane_keeps_at_least_one_row_of_a_small_batch() -> None:
    db = _Session([[], [_row("openaev")], [_row("bulk")]])
    rows = await inbox.claim(db, 2)
    # #5235: the retry lane (one row of a batch of 2) took the last place; the backlog is not read.
    assert _selects(db)[1]._limit_clause.value == 1
    assert [row.id for row in rows] == ["openaev", "bulk"]


async def test_only_bulk_creates_waiting_fill_the_whole_batch() -> None:
    """No other kind waits: its share goes back to the backlog, the bulk keeps its throughput."""
    db = _Session([[], [], [], [_row(i) for i in range(10)]])
    rows = await inbox.claim(db, 10)
    assert len(rows) == 10
    assert _selects(db)[3]._limit_clause.value == 10


async def test_a_batch_full_after_the_fresh_lane_reads_nothing_else() -> None:
    db = _Session([[_row(i) for i in range(2)]])
    await inbox.claim(db, 2)
    assert [type(s).__name__.lower() for s in db.statements] == ["select", "update"]


def test_the_lane_predicate_is_the_partial_index_predicate() -> None:
    """The planner uses a partial index only when the query implies its predicate: one literal text for both."""
    index = next(i for i in CtemSignalInbox.__table__.indexes if i.name == "ix_ctem_signal_inbox_claim_other")
    where = str(index.dialect_options["postgresql"]["where"])
    assert OTHER_KINDS_WHERE in where and "dead_lettered_at IS NULL" in where
    assert [c.name for c in index.columns] == ["attempts", "created_at"]


def test_the_migration_builds_the_model_index() -> None:
    import importlib.util
    from pathlib import Path

    path = next((Path(__file__).parent.parent / "alembic" / "versions").glob("s4973inboxlane1_*.py"))
    spec = importlib.util.spec_from_file_location("s4973inboxlane1", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._INDEX == "ix_ctem_signal_inbox_claim_other"
    assert OTHER_KINDS_WHERE in module._DEFINITION and "dead_lettered_at IS NULL" in module._DEFINITION


def test_the_pass_settings_name_the_other_share() -> None:
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    assert ctem_pass_runs.signal_inbox_settings()["other_share"] == inbox.OTHER_SHARE
