# SPDX-License-Identifier: Apache-2.0

"""#5903: the list reads clear "no running version reported" from the inventory, as the case read does.

The list row computes ``version_unverified`` from its members and validations alone; the case read
(``get_ctem_case``, the case page) reconciles it with the inventory's running versions (#4827). Both
list reads now call ``reconcile_rows_unverified`` on the page they return, so a case reads the same
in the list and in the case read; "not known" stays in both.
"""

from __future__ import annotations

import copy
import inspect
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_versions as case_versions
from app.services import ctem_version_match as match
from app.services import ctem_version_missing as version_missing

CASE_ID = uuid.UUID("00000000-0000-4000-8000-000000005903")

#: An OpenCTI member with no installed version and no version outcome: "no running version reported".
SILENT_MEMBER = SimpleNamespace(source="opencti", cve="CVE-2026-0001", installed_version=None, version_outcomes=None)
#: An OpenCTI member whose running version OpenCTI cannot place: "not known".
UNKNOWN_MEMBER = SimpleNamespace(
    source="opencti",
    cve="CVE-2026-0002",
    installed_version="9.9",
    version_outcomes=[{"version": "9.9", "outcome": "unknown"}],
)


def _answer(version: str, source: str) -> dict[str, Any]:
    """An inventory answer read with its devices (#6705)."""
    return {
        "versions": [{"version": version, "asset_count": 1, "sources": [source]}],
        "devices": {"asset-1": {"versions": [version], "sources": [source]}},
    }


INVENTORY = _answer("17.1.2", "intune")
UNKNOWN_INVENTORY = _answer("unknown", "intune")
VALIDATION_ONLY = _answer("17.1.2", match.VALIDATION_SOURCE)
SIGNAL_ONLY = _answer("17.1.2", "signal")


@pytest.fixture(autouse=True)
def _own_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """#6247: the inventory reads run in a session of their own and are memoised: a stub session, a clean memo."""

    class _Own:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(match, "_open_session", _Own)
    monkeypatch.setattr(match, "_read_memo", {})
    monkeypatch.setattr(match, "_reads_in_flight", {})
    monkeypatch.setattr(match, "_read_slots", None)


class _Result:
    def __init__(self, cases: list[Any]) -> None:
        self._cases = cases

    def scalars(self) -> list[Any]:
        return self._cases


class _Db:
    """One ``execute`` answering the cases; counts the calls so the page is read in one query."""

    def __init__(self, cases: list[Any]) -> None:
        self.cases = cases
        self.calls = 0

    async def execute(self, _query: Any) -> _Result:
        self.calls += 1
        return _Result(self.cases)


def _row(members: list[Any], *, kind: str = "upgrade", case_id: uuid.UUID = CASE_ID) -> dict[str, Any]:
    """The list row's two fields, computed as ``ctem_cases_view.summary`` computes them."""
    marks = version_missing.marks_of(members, members)
    return {
        "id": str(case_id),
        "remediation_kind": kind,
        **match.verdict(marks),
        **({version_missing.MARKS: marks} if marks["marks"] else {}),
    }


def _case_read(row: dict[str, Any], running: dict[str, Any] | None) -> dict[str, Any]:
    """What ``get_ctem_case`` and the case page answer for the same row (#4827)."""
    body = copy.deepcopy(row)
    state = body.pop(version_missing.MARKS, None)
    if state:
        version_missing.clear(state, None, version_missing.inventory_versions(running))
        body.update(match.verdict(state))
    return body


async def _list_read(
    row: dict[str, Any], running: dict[str, Any] | None, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, Any], _Db, list[Any]]:
    read: list[Any] = []

    async def for_case(_db: Any, case: Any, **_kw: Any) -> dict[str, Any] | None:
        read.append(case.id)
        return running

    monkeypatch.setattr(case_versions, "for_case", for_case)
    listed = copy.deepcopy(row)
    db = _Db([SimpleNamespace(id=uuid.UUID(row["id"]), remediation_kind=row["remediation_kind"])])
    await match.reconcile_rows_unverified(db, [listed])  # type: ignore[arg-type]
    return listed, db, read


@pytest.mark.asyncio
async def test_inventory_version_clears_the_list_row_as_the_case_read(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _row([SILENT_MEMBER])
    assert row["version_unverified_reason"] == match.UNVERIFIED_NOT_REPORTED
    listed, db, read = await _list_read(row, INVENTORY, monkeypatch)
    detail = _case_read(row, INVENTORY)
    assert listed["version_unverified"] is False and listed["version_unverified_reason"] is None
    assert (listed["version_unverified"], listed["version_unverified_reason"]) == (
        detail["version_unverified"],
        detail["version_unverified_reason"],
    )
    assert db.calls == 1 and read == [CASE_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [UNKNOWN_INVENTORY, VALIDATION_ONLY, SIGNAL_ONLY, None])
async def test_no_inventory_version_keeps_both_views_unverified(
    running: dict[str, Any] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _row([SILENT_MEMBER])
    listed, _db, _read = await _list_read(row, running, monkeypatch)
    detail = _case_read(row, running)
    assert listed["version_unverified"] is True and detail["version_unverified"] is True
    assert listed["version_unverified_reason"] == detail["version_unverified_reason"] == match.UNVERIFIED_NOT_REPORTED


@pytest.mark.asyncio
async def test_not_known_stays_in_both_views_and_reads_no_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _row([UNKNOWN_MEMBER])
    assert str(row["version_unverified_reason"]).startswith(match.UNVERIFIED_NOT_KNOWN)
    listed, db, read = await _list_read(row, INVENTORY, monkeypatch)
    detail = _case_read(row, INVENTORY)
    assert listed["version_unverified"] is True and detail["version_unverified"] is True
    assert listed["version_unverified_reason"] == detail["version_unverified_reason"]
    # Nothing to reconcile: neither the cases nor the inventory are read.
    assert db.calls == 0 and read == []


@pytest.mark.asyncio
async def test_page_is_read_in_one_case_query_and_unread_inventory_keeps_the_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = [uuid.UUID(int=i + 1) for i in range(3)]
    rows = [_row([SILENT_MEMBER], case_id=i) for i in ids]
    rows.append(_row([SILENT_MEMBER], kind="config", case_id=uuid.UUID(int=99)))
    answers = {ids[0]: INVENTORY, ids[1]: None}

    async def for_case(_db: Any, case: Any, **_kw: Any) -> dict[str, Any] | None:
        if case.id == ids[2]:
            raise RuntimeError("inventory down")
        return answers.get(case.id)

    monkeypatch.setattr(case_versions, "for_case", for_case)
    db = _Db([SimpleNamespace(id=i, remediation_kind="upgrade") for i in ids])
    await match.reconcile_rows_unverified(db, rows)  # type: ignore[arg-type]
    assert db.calls == 1
    assert [r["version_unverified"] for r in rows] == [False, True, True, True]


def test_both_list_reads_reconcile_their_page() -> None:
    from app.api.v1 import ctem_cases as api

    assert "reconcile_rows_unverified" in inspect.getsource(api.list_ctem_cases)
    tool = Path(inspect.getfile(match)).parent / "builtin_tools" / "ctem_cases.py"
    assert "version_match.reconcile_rows_unverified(db, rows)" in tool.read_text(encoding="utf-8")
