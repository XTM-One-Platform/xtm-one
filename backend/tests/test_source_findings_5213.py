# SPDX-License-Identifier: Apache-2.0

"""The findings of one signal source, read by its page (#5213).

The filter, the server sort, the offset page and the total; the case each finding joined. The database is faked: the
statements are compiled for PostgreSQL and checked for the clauses the read relies on.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import exposure_findings as api
from app.services import exposure_findings as ef

ORG = uuid.uuid4()
AT = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def _sql(statement: Any) -> str:
    dialect = cast(Any, postgresql).dialect()
    return str(statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))


def _row(**over: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "source_provider": "opencti",
        "source_kind": "listener",
        "integration_id": "i-1",
        "asset_key": "host-1",
        "finding_key": "CVE-2026-0001",
        "kind": "vulnerability",
        "severity": "high",
        "cvss": 8.1,
        "epss": None,
        "kev": False,
        "fix_available": None,
        "installed_version": None,
        "fixed_version": None,
        "software_vendor": None,
        "software_product": None,
        "software_ecosystem": None,
        "software_purl": None,
        "cwes": None,
        "state": "open",
        "title": "A flaw",
        "source_link": None,
        "external_id": "ext-1",
        "secret_fingerprint": None,
        "identity_keys": [],
        "asset_quality": "stable",
        "trigger_path": "new_vulnerability",
        "first_seen_at": AT,
        "last_seen_at": AT,
        "fixed_at": None,
        "last_used_at": None,
    }
    base.update(over)
    return SimpleNamespace(**base)


class _Result:
    def __init__(self, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self._rows, self._scalar = rows or [], scalar

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows

    def scalar(self) -> Any:
        return self._scalar


class _Db:
    """Answers each execute in order and keeps the SQL it was sent."""

    def __init__(self, answers: list[_Result]) -> None:
        self.answers: list[_Result] = answers
        self.sql: list[str] = []

    async def execute(self, statement: Any) -> _Result:
        self.sql.append(_sql(statement))
        return self.answers.pop(0)


async def test_one_page_filters_by_source_sorts_pages_and_counts_every_match() -> None:
    linked, plain = _row(), _row(external_id=None, finding_key="CVE-2026-0002")
    case_id = uuid.uuid4()
    db = _Db(
        [
            _Result([linked, plain]),
            _Result([("opencti", "ext-1", case_id, "Patch edge", "remediating")]),
            _Result(scalar=5600),
        ]
    )
    flt = ef.FindingFilter(providers=("opencti",), integration_ids=("I-1",), states=())
    page = await ef.list_source_findings(
        cast(AsyncSession, db), ORG, flt, sort="severity", direction="asc", offset=50, limit=25
    )

    assert page["total"] == 5600
    assert [f["finding_key"] for f in page["findings"]] == ["CVE-2026-0001", "CVE-2026-0002"]
    assert page["findings"][0]["case"] == {"id": str(case_id), "title": "Patch edge", "state": "remediating"}
    assert page["findings"][1]["case"] is None
    rows_sql, cases_sql, count_sql = db.sql
    assert "exposure_findings.source_provider IN ('opencti')" in rows_sql
    assert "exposure_findings.integration_id IN ('i-1')" in rows_sql
    assert f"exposure_findings.organization_id = '{ORG}'" in rows_sql
    # Severity sorts by its rank, most severe first, the id last so a page is stable.
    assert "CASE WHEN" in rows_sql and "exposure_findings.id ASC" in rows_sql
    assert "LIMIT 25 OFFSET 50" in rows_sql
    # The case read is scoped to the organization on both sides of the join.
    assert (
        f"ctem_signals.organization_id = '{ORG}'" in cases_sql and f"ctem_cases.organization_id = '{ORG}'" in cases_sql
    )
    # #7344: the counts kept on write answer these filters, whatever the page.
    assert "FROM exposure_finding_counts" in count_sql and "LIMIT" not in count_sql
    assert "source_provider IN ('opencti')" in count_sql and "integration_id IN ('i-1')" in count_sql
    assert f"organization_id = '{ORG}'" in count_sql


async def test_no_finding_with_an_external_id_reads_no_case() -> None:
    db = _Db([_Result([_row(external_id=None)]), _Result(scalar=1)])
    page = await ef.list_source_findings(
        cast(AsyncSession, db), ORG, ef.FindingFilter(providers=("opencti",), states=())
    )
    assert page["findings"][0]["case"] is None and len(db.sql) == 2


def test_every_sort_key_orders_with_the_id_last() -> None:
    for key in ef.SOURCE_SORT_KEYS:
        for direction in ("asc", "desc"):
            order = ef._source_order(key, direction)
            assert len(order) == 2
            assert _sql(order[-1]).startswith("exposure_findings.id")


def test_the_page_size_is_bounded() -> None:
    assert ef.SOURCE_PAGE_MAX == 500


async def test_an_unknown_sort_is_refused_before_any_read() -> None:
    with pytest.raises(HTTPException) as err:
        await api.list_source_findings(
            provider="opencti",
            integration_id="",
            kind=[],
            state=[],
            severity=[],
            seen_since=None,
            q="",
            sort="password",
            direction="desc",
            offset=0,
            limit=50,
            db=cast(AsyncSession, None),
            user=cast(Any, None),
        )
    assert err.value.status_code == 400


async def test_no_organization_reads_an_empty_page(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any) -> None:
        return None

    monkeypatch.setattr(api, "get_primary", _none)
    out = await api.list_source_findings(
        provider="opencti",
        integration_id="i-1",
        kind=[],
        state=[],
        severity=[],
        seen_since=None,
        q="",
        sort="last_seen",
        direction="desc",
        offset=0,
        limit=50,
        db=cast(AsyncSession, None),
        user=cast(Any, None),
    )
    assert out == {"findings": [], "total": 0}


def test_the_route_is_guarded_by_the_ctem_reader() -> None:
    """Every CTEM right reads it, as the source page (#5130); never an open route."""
    route = next(r for r in api.router.routes if getattr(r, "path", "") == "/by-source")
    deps = [d.call for d in route.dependant.dependencies]  # type: ignore[attr-defined]
    assert api.require_ctem_reader in deps
