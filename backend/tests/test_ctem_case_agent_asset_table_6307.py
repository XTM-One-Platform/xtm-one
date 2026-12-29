# SPDX-License-Identifier: Apache-2.0

"""The agents' case read serves the case page's per-asset table and provenance (#6307 slice D).

``get_ctem_case`` (both the case tools and the ``ctem`` group's enriched read go through
``case_read_extra``) answers ``asset_table`` and ``provenance`` from ``ctem_case_asset_table``, the
module the case page reads, never a second fold: on the ctem.one shape (six Defender signals and one
OpenCTI signal, three laptops still open at the source) the agent reads six rows with the state per
source. ``issues`` and ``assets`` stay served, so the change is additive.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import case_asset_table as table
from tests.test_ctem_case_asset_table_6307 import LAPTOPS, OPEN, _affected, _case, _Db, _defender_findings
from tests.test_source_findings_5213 import _Result


def _ctem_one_db(ids: dict[str, uuid.UUID]) -> _Db:
    signals = [("defender", f"dfn-{i}") for i in range(6)] + [("opencti", "rel-1")]
    # The two empty answers: no finding on a replaced record, no last contact (#6688).
    names = _Result([(ids[n], n) for n in LAPTOPS])
    return _Db([_Result(signals), _Result(_defender_findings(ids)), _Result([]), names, _Result([])])


async def test_the_agent_read_gives_the_six_rows_with_the_state_per_source(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = {name: uuid.uuid4() for name in LAPTOPS}
    seen: list[Any] = []

    async def _affected_for_case(_db: Any, case: Any, rendered: Any, **_: Any) -> dict[str, Any]:
        seen.append(rendered)
        return _affected(ids)

    monkeypatch.setattr(table, "affected_for_case", _affected_for_case)
    rendered = {"issues": [], "details_unavailable": ["OpenAEV"]}
    out = await table.agent_read(cast(AsyncSession, _ctem_one_db(ids)), _case("resolved"), rendered)

    assert seen == [rendered]
    rows = out["asset_table"]["rows"]
    assert len(rows) == 6 and out["asset_table"]["total"] == 6 and out["asset_table"]["more"] == 0
    assert {r["name"] for r in rows[:3]} == OPEN
    assert {r["name"]: r["sources"][0]["state"] for r in rows} == {
        n: ("open" if n in OPEN else "fixed") for n in LAPTOPS
    }
    assert out["asset_table"]["state_conflict"] is True
    assert out["asset_table"]["sources_unread"] == ["OpenAEV"]
    assert out["provenance"] == {
        "by_source": [{"provider": "defender", "count": 6}, {"provider": "opencti", "count": 1}],
        "total": 7,
    }


async def test_an_agent_read_that_fails_says_so_never_an_empty_table(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _broken(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("statement timeout")

    monkeypatch.setattr(table, "affected_for_case", _broken)
    out = await table.agent_read(cast(AsyncSession, _Db([])), _case(), {"issues": []})
    assert out == {"asset_table": None, "provenance": None, "asset_table_unread": True}


def test_the_agent_table_is_capped_with_the_rest_counted() -> None:
    rows = [{"name": f"host-{i}"} for i in range(table.AGENT_ROWS + 7)]
    out = table.for_agents({"asset_table": {"rows": rows, "total": len(rows), "more": 0}, "provenance": {"total": 1}})
    assert len(out["asset_table"]["rows"]) == table.AGENT_ROWS
    assert out["asset_table"]["more"] == 7 and out["asset_table"]["total"] == len(rows)
    assert out["provenance"] == {"total": 1}


@pytest.mark.asyncio
async def test_get_ctem_case_extra_carries_the_asset_table_and_provenance(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.builtin_tools import ctem_cases
    from app.services.ctem.cases import case_routing as ctem_case_routing
    from app.services.ctem.decisions import gate_order as ctem_gate_order
    from app.services.ctem.validation import validation_scopes as ctem_validation_scopes

    async def _places(_db: Any, _ids: Any) -> dict[str, Any]:
        return {}

    async def _decisions(_case_id: str, *, user_id: str, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def _scopes(_db: Any, _case: Any, _rendered: Any) -> None:
        return None

    async def _agent_read(_db: Any, case: Any, _rendered: Any) -> dict[str, Any]:
        return {"asset_table": {"rows": [{"name": "lapt-fili-0028"}], "total": 1}, "provenance": {"total": 7}}

    monkeypatch.setattr(ctem_case_routing, "catch_up_places", _places)
    monkeypatch.setattr(ctem_gate_order, "pending_decisions", _decisions)
    monkeypatch.setattr(ctem_validation_scopes, "for_case", _scopes)
    monkeypatch.setattr(table, "agent_read", _agent_read)
    case = _case()
    case.validations, case.remediation_kind, case.product_label = [], "config", None
    extra = await ctem_cases.case_read_extra(None, case, {"issues": []}, None, user_id="u-1")  # type: ignore[arg-type]
    assert extra["asset_table"]["rows"] == [{"name": "lapt-fili-0028"}]
    assert extra["provenance"] == {"total": 7}
