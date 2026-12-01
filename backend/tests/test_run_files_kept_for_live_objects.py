"""Files a live object names survive the deletion paths that are not the file sweep (#2922).

``file_retention.sweep`` already keeps a file a saved presentation, a report, a
video, an open work item, a workset item or an active shared state names
(``file_retention.referenced``). Three other paths hard-deleted such files and
left a deck drawing an empty space where its picture was: the check-file sweep,
the administrator's storage purge and the deletion of the run that made the file.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import Update

from app.services import file_cleanup


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]


class _Session:
    """Answers the SELECT of the run's file ids, then records every statement."""

    def __init__(self, file_ids: list[Any]) -> None:
        self.file_ids = list(file_ids)
        self.statements: list[Any] = []

    async def execute(self, statement: Any, *a: Any, **k: Any) -> Any:
        self.statements.append(statement)
        ids = self.file_ids
        return SimpleNamespace(scalars=lambda: iter(ids))


def test_a_run_deletion_detaches_the_files_a_deck_names_and_deletes_the_rest() -> None:
    run = uuid.uuid4()
    on_deck, scratch = uuid.uuid4(), uuid.uuid4()
    session: Any = _Session([on_deck, scratch])
    delete = AsyncMock(return_value=1)
    with (
        patch("app.services.file_retention.referenced", AsyncMock(return_value={str(on_deck)})) as referenced,
        patch.object(file_cleanup, "delete_file_attachments", delete),
    ):
        assert asyncio.run(file_cleanup.delete_run_files(session, [run])) == 1

    assert referenced.await_args is not None and delete.await_args is not None
    assert {str(fid) for fid in referenced.await_args.args[1]} == {str(on_deck), str(scratch)}
    updates = [s for s in session.statements if isinstance(s, Update)]
    assert len(updates) == 1
    sql = _sql(updates[0])
    assert "assignment_run_id=NULL" in sql.replace(" ", "")
    assert str(on_deck) in sql and str(scratch) not in sql
    # The detach runs before the delete, so the kept file no longer matches it.
    assert delete.await_args.kwargs == {"assignment_run_id": [run]}


def test_a_run_whose_files_nothing_names_deletes_them_all_without_an_update() -> None:
    run = uuid.uuid4()
    session: Any = _Session([uuid.uuid4()])
    delete = AsyncMock(return_value=1)
    with (
        patch("app.services.file_retention.referenced", AsyncMock(return_value=set())),
        patch.object(file_cleanup, "delete_file_attachments", delete),
    ):
        assert asyncio.run(file_cleanup.delete_run_files(session, [run])) == 1
    assert not [s for s in session.statements if isinstance(s, Update)]


def test_no_run_reads_nothing() -> None:
    session: Any = _Session([])
    assert asyncio.run(file_cleanup.delete_run_files(session, [])) == 0
    assert asyncio.run(file_cleanup.delete_run_files(session, [None])) == 0
    assert session.statements == []


def test_the_storage_purge_keeps_a_check_file_a_deck_names() -> None:
    from app.services import storage_purge

    kept, free = uuid.uuid4(), uuid.uuid4()
    made = datetime(2026, 11, 1, tzinfo=UTC)
    rows = MagicMock()
    rows.all.return_value = [(kept, made, 10), (free, made, 20)]
    empty = MagicMock()
    empty.all.return_value = []
    db: Any = SimpleNamespace(execute=AsyncMock(side_effect=[rows, empty]), commit=AsyncMock())
    with patch("app.services.file_retention.referenced", AsyncMock(return_value={str(kept)})):
        tally = asyncio.run(storage_purge._agent_check(db, datetime(2026, 11, 20, tzinfo=UTC), dry_run=True, limit=100))
    assert tally["kept_in_use"] == 1
    assert tally["count"] == 1 and tally["bytes"] == 20
