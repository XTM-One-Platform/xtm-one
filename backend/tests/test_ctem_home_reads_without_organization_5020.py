# SPDX-License-Identifier: Apache-2.0

"""#5020: the home dashboard reads answer a valid empty payload when no primary organization exists.

The organization context is optional: a deployment that never fills it is a normal, permanent
state, so every read the home and its cards make answers 200 with a well-formed payload, never
the 404 "No organization set up yet" the exposure funnel and the number tiles showed as a failed
read. An unknown ``/counts`` dimension still answers 422.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from app.api.v1 import ctem_cases as cases_route
from app.api.v1 import ctem_signals as signals_route
from app.api.v1 import exposure_findings as findings_route
from app.services.ctem.signals import signals as ctem_signals


async def _no_primary(_db: Any) -> None:
    return None


async def _must_not_read(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("no organization: the route must not read organization-scoped rows")


@pytest.fixture
def no_organization(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (signals_route, cases_route, findings_route):
        monkeypatch.setattr(module, "get_primary", _no_primary)
        monkeypatch.setattr(module, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(signals_route.signals, "count_signals", _must_not_read)


@pytest.mark.usefixtures("no_organization")
async def test_the_counts_answer_an_empty_count_without_an_organization() -> None:
    answer = await signals_route.count_ctem_signals(
        group_by=["state", "source", "state"],
        recorded_since=None,
        db=None,
        user=None,  # type: ignore[arg-type]
    )
    assert answer == {"total": 0, "group_by": ["state", "source"], "rows": []}


@pytest.mark.usefixtures("no_organization")
async def test_the_hourly_tiles_read_answers_an_empty_count_without_an_organization() -> None:
    answer = await signals_route.count_ctem_signals(
        group_by=["recorded_hour", "state"],
        recorded_since=None,
        db=None,
        user=None,  # type: ignore[arg-type]
    )
    assert answer["total"] == 0 and answer["rows"] == []


@pytest.mark.usefixtures("no_organization")
async def test_an_unknown_dimension_still_answers_422_without_an_organization() -> None:
    with pytest.raises(HTTPException) as caught:
        await signals_route.count_ctem_signals(group_by=["colour"], recorded_since=None, db=None, user=None)  # type: ignore[arg-type]
    assert caught.value.status_code == 422
    assert "group_by takes one or more of" in str(caught.value.detail)
    for dimension in ctem_signals.COUNT_DIMENSIONS:
        assert dimension in str(caught.value.detail)


@pytest.mark.usefixtures("no_organization")
async def test_the_signal_routes_are_empty_without_an_organization() -> None:
    assert await signals_route.list_ctem_signal_routes(db=None, user=None) == {"routes": []}  # type: ignore[arg-type]


@pytest.mark.usefixtures("no_organization")
async def test_the_added_sources_are_empty_without_an_organization() -> None:
    answer = await signals_route.list_ctem_added_sources(
        q="",
        provider=[],
        integration_id="",
        paused=None,
        state=[],
        kind=[],
        sort="name:asc",
        offset=0,
        limit=50,
        db=None,  # type: ignore[arg-type]
        user=None,  # type: ignore[arg-type]
    )
    assert answer == {"total": 0, "offset": 0, "limit": 50, "sources": []}


@pytest.mark.usefixtures("no_organization")
async def test_the_attack_surface_passes_say_why_empty_without_an_organization() -> None:
    answer = await signals_route.list_attack_surface_passes(limit=10, db=None, _admin=None)  # type: ignore[arg-type]
    assert answer["passes"] == []
    assert answer["why_empty"] == signals_route.NO_ORGANIZATION_SURFACE_REASON


@pytest.mark.usefixtures("no_organization")
async def test_the_exposure_findings_are_empty_without_an_organization() -> None:
    answer = await findings_route.list_exposure_findings(
        provider=[],
        integration_id=[],
        kind=[],
        state=["open"],
        severity=[],
        kev=None,
        min_cvss=None,
        min_epss=None,
        stable_assets_only=False,
        seen_since=None,
        q="",
        limit=100,
        cursor=None,
        db=None,  # type: ignore[arg-type]
        user=None,  # type: ignore[arg-type]
    )
    assert answer == {"findings": [], "next_cursor": None, "total": 0}


@pytest.mark.usefixtures("no_organization")
async def test_the_pqc_compliance_lists_every_requirement_unmeasured_without_an_organization() -> None:
    from app.services.ctem.surface import pqc_compliance as compliance

    answer = await cases_route.ctem_pqc_compliance(db=None, user=None)  # type: ignore[arg-type]
    assert answer["group_rows"] == []
    assert len(answer["requirements"]) == len(compliance.REQUIREMENTS)
    assert not any(key.startswith("_") for key in answer)


def test_no_home_read_of_the_signals_api_raises_the_organization_404() -> None:
    # The GET routes a page reads (lists, counts, catalogs) never go through _organization_id,
    # which 404s; only writes and one-object reads keep it.
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(signals_route))
    reads = ("count_ctem_signals", "list_ctem_signal_routes", "list_ctem_added_sources", "list_attack_surface_passes")
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name in reads:
            called = {c.func.id for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
            assert "_organization_id" not in called, node.name
