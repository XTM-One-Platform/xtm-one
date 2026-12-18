# SPDX-License-Identifier: Apache-2.0

"""One finding's page and its cases (#5596).

The finding read with the inventory asset it sits on and every case its signals joined; the source page's rows with
the asset's name; the findings of one case. The database is faked: the statements are compiled for PostgreSQL and
checked for the clauses the reads rely on.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any, cast

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import ctem_cases as cases_api
from app.api.v1 import exposure_findings as api
from app.services import exposure_findings as ef
from tests.test_source_findings_5213 import AT, ORG, _Db, _Result, _row


class _OneResult(_Result):
    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


async def test_a_finding_reads_with_its_asset_name_and_every_case_its_signals_joined() -> None:
    asset_id = uuid.uuid4()
    row = _row(asset_id=asset_id, asset_key="2169024")
    first, second = uuid.uuid4(), uuid.uuid4()
    db = _Db(
        [
            _OneResult([row]),
            _Result([(asset_id, "Filigran/xtm-one")]),
            _Result(
                [
                    ("opencti", "ext-1", first, "Patch edge", "remediating"),
                    ("opencti", "ext-1", first, "Patch edge", "remediating"),
                    ("opencti", "ext-1", second, "Upgrade lodash", "new"),
                ]
            ),
        ]
    )
    found = await ef.get_finding(cast(AsyncSession, db), ORG, row.id)

    assert found is not None
    assert found["asset_id"] == str(asset_id) and found["asset_name"] == "Filigran/xtm-one"
    # Every case once, most recently updated first; ``case`` keeps the tables' single column.
    assert [c["id"] for c in found["cases"]] == [str(first), str(second)]
    assert found["case"] == {"id": str(first), "title": "Patch edge", "state": "remediating"}
    finding_sql, asset_sql, cases_sql = db.sql
    assert f"exposure_findings.organization_id = '{ORG}'" in finding_sql and f"'{row.id}'" in finding_sql
    assert f"organization_assets.organization_id = '{ORG}'" in asset_sql
    assert "ORDER BY ctem_cases.updated_at DESC" in cases_sql


async def test_an_asset_gone_from_the_inventory_reads_as_unlinked() -> None:
    row = _row(asset_id=uuid.uuid4(), external_id=None)
    db = _Db([_OneResult([row]), _Result([])])
    found = await ef.get_finding(cast(AsyncSession, db), ORG, row.id)
    assert found is not None and found["asset_id"] is None and found["asset_name"] is None
    assert found["cases"] == [] and found["case"] is None


async def test_no_such_finding_is_none_and_the_route_answers_404(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _Db([_OneResult([])])
    assert await ef.get_finding(cast(AsyncSession, db), ORG, uuid.uuid4()) is None

    async def _primary(_db: Any) -> Any:
        return type("P", (), {"id": ORG})()

    monkeypatch.setattr(api, "get_primary", _primary)
    with pytest.raises(HTTPException) as caught:
        await api.get_exposure_finding(uuid.uuid4(), db=cast(AsyncSession, _Db([_OneResult([])])), user=cast(Any, None))
    assert caught.value.status_code == 404


async def test_the_source_page_names_the_inventory_asset_never_the_raw_key() -> None:
    asset_id = uuid.uuid4()
    linked, plain = (
        _row(asset_id=asset_id, asset_key="2169024", external_id=None),
        _row(asset_id=None, external_id=None),
    )
    db = _Db([_Result([linked, plain]), _Result([(asset_id, "Filigran/xtm-one")]), _Result(scalar=2)])
    page = await ef.list_source_findings(
        cast(AsyncSession, db), ORG, ef.FindingFilter(providers=("aikido",), states=())
    )
    assert page["findings"][0]["asset_name"] == "Filigran/xtm-one"
    assert page["findings"][0]["asset_id"] == str(asset_id)
    assert page["findings"][1]["asset_name"] is None and page["findings"][1]["asset_id"] is None


async def test_the_findings_of_a_case_are_matched_by_signal_open_first_newest_first() -> None:
    case_id = uuid.uuid4()
    old_open = _row(external_id="ext-1", last_seen_at=AT - timedelta(days=2))
    new_open = _row(external_id="ext-2", last_seen_at=AT)
    fixed = _row(external_id="ext-3", state="fixed", last_seen_at=AT + timedelta(days=1))
    db = _Db(
        [
            _Result([("opencti", "ext-1"), ("opencti", "ext-2"), ("opencti", "ext-3")]),
            _Result([fixed, old_open, new_open]),
        ]
    )
    out = await ef.findings_of_case(cast(AsyncSession, db), ORG, case_id)
    assert out["total"] == 3
    assert [f["external_id"] for f in out["findings"]] == ["ext-2", "ext-1", "ext-3"]
    signals_sql, findings_sql = db.sql
    assert (
        f"ctem_signals.case_id = '{case_id}'" in signals_sql
        and f"ctem_signals.organization_id = '{ORG}'" in signals_sql
    )
    assert f"exposure_findings.organization_id = '{ORG}'" in findings_sql


async def test_a_case_with_no_signal_source_id_reads_no_finding() -> None:
    db = _Db([_Result([])])
    assert await ef.findings_of_case(cast(AsyncSession, db), ORG, uuid.uuid4()) == {"findings": [], "total": 0}
    assert len(db.sql) == 1


async def test_the_case_findings_route_answers_404_to_a_reader_who_cannot_see_the_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _hidden(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(cases_api, "visible_case", _hidden)
    monkeypatch.setattr(cases_api, "_require_xtm_one", lambda: None)
    with pytest.raises(HTTPException) as caught:
        await cases_api.get_ctem_case_findings(
            uuid.uuid4(), db=cast(AsyncSession, _Db([])), user=cast(Any, type("U", (), {"id": uuid.uuid4()})())
        )
    assert caught.value.status_code == 404


def test_the_finding_route_is_declared_after_every_static_path() -> None:
    paths = [getattr(r, "path", "") for r in api.router.routes]
    assert paths.index("/{finding_id}") == len(paths) - 1
