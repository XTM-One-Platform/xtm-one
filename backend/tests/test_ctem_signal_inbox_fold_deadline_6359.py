# SPDX-License-Identifier: Apache-2.0

"""#6359: the backlog reads of a drain batch end by a share of its time, so the batch reaches its recordings.

On ctem.one (19 Dec 2026, 13:47-13:51Z) ``absorb_waiting`` / ``_fold_into_later`` ran before the per-row deadline
check of ``drain``, unbounded in time, under a 6,500-event OpenCTI create burst: the pass ran past its budget and
grace, was cancelled, and the batch settled nothing (33 cuts in an hour). They now carry a server statement timeout
at ``fold_until`` and stop merging past it.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.integrations.providers.opencti import deliveries as opencti
from app.services.ctem.cases import inbox_drain
from app.services.ctem.signals import signal_inbox as inbox

CVE = "CVE-2026-635901"


def _has(n: int, source: str) -> dict[str, Any]:
    return {
        "type": "create",
        "data": {
            "type": "relationship",
            "relationship_type": "has",
            "id": f"relationship--{n:08d}",
            "target_ref": "vulnerability--0001",
            "extensions": {
                opencti.OPENCTI_EXTENSION: {"id": f"internal-{n}", "source_value": source, "target_value": CVE}
            },
        },
    }


def _row(row_id: int, payload: dict[str, Any]) -> tuple[Any, ...]:
    return (row_id, "opencti", "i", "create", payload, True, 0, row_id)


class _Session:
    def __init__(self, waiting: list[Any]) -> None:
        self.waiting = waiting
        self.statements: list[str] = []
        self.params: list[Any] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_e: Any) -> bool:
        return False

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self.statements.append(str(statement.compile(dialect=postgresql.dialect())))  # type: ignore[no-untyped-call]
        self.params.append(params)
        return SimpleNamespace(all=lambda: self.waiting, scalars=lambda: SimpleNamespace(all=lambda: []))

    async def commit(self) -> None:
        return None


def test_the_fold_bound_is_a_share_of_the_time_before_the_last_recording() -> None:
    assert inbox.fold_until(None) is None
    deadline = 100.0 + inbox.RECORD_TIMEOUT_SECONDS + 10.0
    assert inbox.fold_until(deadline, now=100.0) == pytest.approx(100.0 + 10.0 * inbox.FOLD_SHARE)
    # Past the last recording's start: no time for the backlog reads at all.
    assert inbox.fold_until(100.0, now=100.0) == pytest.approx(100.0)


async def test_each_backlog_read_runs_under_a_server_timeout_at_its_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    mine = _row(1, _has(1, "google chrome 1.0"))
    for read in (inbox.absorb_waiting, inbox._superseded, inbox._fold_into_later):
        session = _Session([])
        monkeypatch.setattr(database, "async_session", lambda session=session: session)
        await read([mine], until=102.5)
        assert "statement_timeout" in session.statements[0], read.__name__
        assert session.params[0] == {"ms": "2500"}, read.__name__


async def test_out_of_time_the_backlog_reads_read_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(database, "async_session", lambda: pytest.fail("no read once the bound is past"))
    mine = _row(1, _has(1, "google chrome 1.0"))
    assert await inbox.absorb_waiting([mine], until=100.0) == ([mine], 0)
    assert await inbox._superseded([mine], until=100.05) == set()
    assert await inbox._fold_into_later([mine], until=99.0) == set()


async def test_without_a_bound_the_reads_are_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    session = _Session([])
    monkeypatch.setattr(database, "async_session", lambda: session)
    mine = _row(1, _has(1, "google chrome 1.0"))
    assert await inbox.absorb_waiting([mine]) == ([mine], 0)
    assert not any("statement_timeout" in sql for sql in session.statements)


async def test_drain_bounds_its_backlog_reads_by_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    seen: dict[str, Any] = {}

    class _Ctx:
        async def __aenter__(self) -> _Ctx:
            return self

        async def __aexit__(self, *_e: Any) -> bool:
            return False

        async def commit(self) -> None:
            return None

    rows = [
        SimpleNamespace(
            id=1,
            provider="opencti",
            integration_id="i",
            event_key="create",
            payload=_has(1, "google chrome 1.0"),
            verified=True,
            attempts=0,
            created_at=1,
        )
    ]

    async def claim(_db: Any, limit: int, **_k: Any) -> list[Any]:
        return rows

    async def absorb(batch: list[Any], **kw: Any) -> tuple[list[Any], int]:
        seen["absorb"] = kw.get("until")
        return batch, 0

    async def superseded(_batch: Any, **kw: Any) -> set[Any]:
        seen["superseded"] = kw.get("until")
        return set()

    async def later(_batch: Any, **kw: Any) -> set[Any]:
        seen["later"] = kw.get("until")
        return set()

    async def record_row(_row: Any, _counts: Any) -> bool:
        return True

    async def done(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(database, "async_session", lambda: _Ctx())
    monkeypatch.setattr(inbox, "claim", claim)
    monkeypatch.setattr(inbox, "absorb_waiting", absorb)
    monkeypatch.setattr(inbox, "_superseded", superseded)
    monkeypatch.setattr(inbox, "_fold_into_later", later)
    monkeypatch.setattr(inbox, "settles_as_noop", lambda *_a, **_k: False)
    monkeypatch.setattr(inbox_drain, "_record_row", record_row)
    monkeypatch.setattr(inbox, "_delete_many", done)
    monkeypatch.setattr(inbox, "_give_back", done)
    await inbox_drain.drain(10, deadline=120.0)
    expected = inbox.fold_until(120.0, now=100.0)
    assert seen == {"absorb": expected, "superseded": expected, "later": expected}
