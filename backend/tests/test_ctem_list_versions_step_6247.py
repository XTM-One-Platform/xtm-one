# SPDX-License-Identifier: Apache-2.0

"""#6247: the Cases list's versions step is shared, bounded and never silent.

On ctem.one (1,365 cases) ``reconcile_rows_unverified`` ran ``for_case`` once per row of every
request, on the request's session: ``versions;dur`` 4 to 113 s, the pool at 19/20. Now each case's
inventory answer is kept per case version and shared by concurrent reads (one read in flight per
case), read in a session of its own with bounded concurrency, and the page waits a budget at most.
A row whose read failed or did not answer says so (``version_inventory_unread``) and the list
answers its id (``versions_unread``), never a log line alone.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_versions as case_versions
from app.services import ctem_version_match as match
from app.services import ctem_version_missing as version_missing

INVENTORY = {
    "versions": [{"version": "17.1.2", "asset_count": 1, "sources": ["intune"]}],
    "devices": {"asset-1": {"versions": ["17.1.2"], "sources": ["intune"]}},
}
SILENT = SimpleNamespace(source="opencti", cve="CVE-2026-0001", installed_version=None, version_outcomes=None)
UPDATED = datetime(2026, 12, 19, 6, 0, tzinfo=UTC)


class _Result:
    def __init__(self, cases: list[Any]) -> None:
        self._cases = cases

    def scalars(self) -> list[Any]:
        return self._cases


class _Db:
    """The request session: answers the page's cases, counts its calls (the inventory never uses it)."""

    def __init__(self, cases: list[Any]) -> None:
        self.cases = cases
        self.calls = 0

    async def execute(self, _query: Any) -> _Result:
        self.calls += 1
        return _Result(self.cases)


class _Own:
    opened = 0

    async def __aenter__(self) -> object:
        _Own.opened += 1
        return object()

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    _Own.opened = 0
    monkeypatch.setattr(match, "_open_session", _Own)
    monkeypatch.setattr(match, "_read_memo", {})
    monkeypatch.setattr(match, "_reads_in_flight", {})
    monkeypatch.setattr(match, "_read_slots", None)


def _rows(n: int) -> tuple[list[dict[str, Any]], list[Any]]:
    ids = [uuid.UUID(int=i + 1) for i in range(n)]
    rows = [
        {
            "id": str(i),
            "remediation_kind": "upgrade",
            "version_unverified": True,
            "version_unverified_reason": match.UNVERIFIED_NOT_REPORTED,
            # #6705: what the row leaves to read; the issue names no device, so any reading of the product answers.
            version_missing.MARKS: version_missing.marks_of([SILENT], [SILENT]),
        }
        for i in ids
    ]
    cases = [SimpleNamespace(id=i, remediation_kind="upgrade", updated_at=UPDATED, organization_id=None) for i in ids]
    return rows, cases


@pytest.mark.asyncio
async def test_concurrent_reads_share_one_inventory_read_per_case(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    async def for_case(db: Any, case: Any, **_kw: Any) -> dict[str, Any]:
        calls.append(case.id)
        assert not isinstance(db, _Db)  # never the request's session
        await asyncio.sleep(0.01)
        return INVENTORY

    monkeypatch.setattr(case_versions, "for_case", for_case)
    pages = [_rows(25) for _ in range(5)]
    dbs = [_Db(cases) for _rows_, cases in pages]
    unread = await asyncio.gather(
        *(match.reconcile_rows_unverified(db, rows) for db, (rows, _c) in zip(dbs, pages, strict=True))  # type: ignore[arg-type]
    )
    # 5 concurrent pages of the same 25 cases: 25 inventory reads, never 125.
    assert len(calls) == 25 and len(set(calls)) == 25
    assert unread == [[]] * 5
    assert all(r["version_unverified"] is False for rows, _c in pages for r in rows)
    # The next read is served from the memo: no inventory read, no session opened.
    opened = _Own.opened
    rows, cases = _rows(25)
    assert await match.reconcile_rows_unverified(_Db(cases), rows) == []  # type: ignore[arg-type]
    assert len(calls) == 25 and _Own.opened == opened
    assert all(r["version_unverified"] is False for r in rows)


@pytest.mark.asyncio
async def test_reads_run_at_most_the_bounded_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    running = 0
    peak = 0

    async def for_case(_db: Any, _case: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return INVENTORY

    monkeypatch.setattr(case_versions, "for_case", for_case)
    rows, cases = _rows(40)
    db = _Db(cases)
    await match.reconcile_rows_unverified(db, rows, budget=5.0)  # type: ignore[arg-type]
    assert peak <= match.READ_CONCURRENCY
    # One query on the request session for the whole page, whatever its size.
    assert db.calls == 1


@pytest.mark.asyncio
async def test_a_case_change_is_read_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    async def for_case(_db: Any, case: Any, **_kw: Any) -> dict[str, Any]:
        calls.append(case.updated_at)
        return INVENTORY

    monkeypatch.setattr(case_versions, "for_case", for_case)
    rows, cases = _rows(1)
    await match.reconcile_rows_unverified(_Db(cases), rows)  # type: ignore[arg-type]
    rows, cases = _rows(1)
    cases[0].updated_at = datetime(2026, 12, 19, 7, 0, tzinfo=UTC)
    await match.reconcile_rows_unverified(_Db(cases), rows)  # type: ignore[arg-type]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_failed_read_surfaces_in_the_row_and_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    async def for_case(_db: Any, _case: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("canceling statement due to statement timeout")
        return INVENTORY

    monkeypatch.setattr(case_versions, "for_case", for_case)
    rows, cases = _rows(1)
    unread = await match.reconcile_rows_unverified(_Db(cases), rows)  # type: ignore[arg-type]
    assert unread == [rows[0]["id"]]
    assert rows[0]["version_inventory_unread"] == match.UNREAD_FAILED
    assert rows[0]["version_unverified"] is True
    # A failure is never memoised: the next read tries again and answers.
    rows, cases = _rows(1)
    assert await match.reconcile_rows_unverified(_Db(cases), rows) == []  # type: ignore[arg-type]
    assert attempts == 2 and rows[0]["version_unverified"] is False
    assert "version_inventory_unread" not in rows[0]


@pytest.mark.asyncio
async def test_a_slow_read_answers_pending_then_serves_the_next_read(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()

    async def for_case(_db: Any, _case: Any, **_kw: Any) -> dict[str, Any]:
        await release.wait()
        return INVENTORY

    monkeypatch.setattr(case_versions, "for_case", for_case)
    rows, cases = _rows(1)
    unread = await match.reconcile_rows_unverified(_Db(cases), rows, budget=0.01)  # type: ignore[arg-type]
    assert unread == [rows[0]["id"]]
    assert rows[0]["version_inventory_unread"] == match.UNREAD_PENDING
    # The read goes on past the page's budget and serves the next one.
    release.set()
    for _ in range(50):
        if not match._reads_in_flight:
            break
        await asyncio.sleep(0.01)
    rows, cases = _rows(1)
    assert await match.reconcile_rows_unverified(_Db(cases), rows, budget=0.01) == []  # type: ignore[arg-type]
    assert rows[0]["version_unverified"] is False


def test_both_list_reads_answer_the_unread_rows() -> None:
    from pathlib import Path

    from app.api.v1 import ctem_cases as api

    source = inspect.getsource(api.list_ctem_cases)
    assert "versions_unread = await version_match.reconcile_rows_unverified(db, rows)" in source
    assert '"versions_unread": versions_unread' in source
    tool = Path(inspect.getfile(match)).parent / "builtin_tools" / "ctem_cases.py"
    assert "versions_unread = await version_match.reconcile_rows_unverified(db, rows)" in tool.read_text(
        encoding="utf-8"
    )
