# SPDX-License-Identifier: Apache-2.0

"""#4671: a batch absorbs the backlog's waiting deliveries of its software signals (NVD ``has`` waves).

One NVD import delivers one ``has`` relationship per affected version: 9,833 for one Chrome CVE on
ctem.one (11 Dec 2026), each a waiting delivery, each a recording of about 1.2 s on a CPU-bound
worker. The batch's row of each signal now takes the versions of the waiting deliveries of that
signal in one transaction (written on the row, then the absorbed rows deleted): the signal records
once a batch with every version, and nothing is dropped.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import deliveries as opencti
from app.services.ctem.signals import signal_inbox as inbox
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signals

CVE = "CVE-2026-467101"


def _has(n: int, source: str, *, cve: str = CVE) -> dict[str, Any]:
    return {
        "type": "create",
        "data": {
            "type": "relationship",
            "relationship_type": "has",
            "id": f"relationship--{n:08d}",
            "target_ref": "vulnerability--0001",
            "extensions": {
                opencti.OPENCTI_EXTENSION: {"id": f"internal-{n}", "source_value": source, "target_value": cve}
            },
        },
    }


def _row(row_id: int, payload: dict[str, Any]) -> tuple[Any, ...]:
    return (row_id, "opencti", "i", "create", payload, True, 0, row_id)


def _waiting(row_id: int, payload: dict[str, Any]) -> Any:
    return SimpleNamespace(
        id=row_id,
        provider="opencti",
        integration_id="i",
        event_key="create",
        payload=payload,
        object_key=inbox.signal_key("opencti", "i", "create", payload),
    )


class _Session:
    def __init__(self, waiting: list[Any], fail: bool = False) -> None:
        self.waiting = waiting
        self.fail = fail
        self.statements: list[Any] = []
        self.committed = False

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_e: Any) -> bool:
        return False

    async def execute(self, statement: Any) -> Any:
        if self.fail:
            raise ConnectionError("database down")
        self.statements.append(statement)
        return SimpleNamespace(all=lambda: self.waiting)

    async def commit(self) -> None:
        self.committed = True


def _total(payload: dict[str, Any]) -> int:
    found = listeners.match("opencti", "create", payload)
    assert found is not None
    return int(found[1]["evidence"][signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE])


async def test_a_wave_of_one_signal_records_once_with_every_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    mine = _row(1, _has(1, "google chrome 1.0"))
    waiting = [_waiting(n, _has(n, f"google chrome {n}.0")) for n in range(2, 1502)]
    session = _Session(waiting)
    monkeypatch.setattr(database, "async_session", lambda: session)
    batch, absorbed = await inbox.absorb_waiting([mine])
    assert absorbed == 1500
    assert session.committed
    # The read, the payload written on the batch's row, the absorbed rows deleted: one transaction.
    from sqlalchemy.dialects import postgresql

    sql = [str(s.compile(dialect=postgresql.dialect())) for s in session.statements]  # type: ignore[no-untyped-call]
    assert "FOR UPDATE" in sql[0] and "SKIP LOCKED" in sql[0]
    assert sql[1].startswith("UPDATE ctem_signal_inbox") and sql[2].startswith("DELETE FROM ctem_signal_inbox")
    # Nothing lost: the batch's row counts its own version and every absorbed one.
    assert _total(batch[0][4]) == 1501
    assert batch[0][0] == 1


async def test_other_signals_and_other_deliveries_are_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    other = _row(1, {"type": "update", "data": {"type": "vulnerability", "id": "vulnerability--1"}})
    monkeypatch.setattr(database, "async_session", lambda: pytest.fail("no read for a batch with no software signal"))
    assert await inbox.absorb_waiting([other]) == ([other], 0)
    mine = _row(1, _has(1, "google chrome 1.0"))
    monkeypatch.setattr(database, "async_session", lambda: _Session([]))
    assert await inbox.absorb_waiting([mine]) == ([mine], 0)


async def test_a_failed_read_absorbs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    mine = _row(1, _has(1, "google chrome 1.0"))
    monkeypatch.setattr(database, "async_session", lambda: _Session([], fail=True))
    assert await inbox.absorb_waiting([mine]) == ([mine], 0)
