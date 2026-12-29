# SPDX-License-Identifier: Apache-2.0

"""The Cases list's server mode on the route (#6141): one page of the Open scope out of 1,300 cases.

The page holds no resolved case, ``total`` counts the open cases, the chips count the whole read, and the
history (positions) is read once for the open cases alone, never for the 1,260 resolved ones. Deterministic:
the reads are counted (skill s.17).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.api.v1 import ctem_cases as api_module
from app.models.ctem_case import CtemCaseIssue
from app.services.ctem.cases import cases_store as store
from tests.test_ctem_cases_api import _case, api  # noqa: F401  (the shared fixture)

RESOLVED, OPEN = 1260, 40


@pytest.fixture
def many(api: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    cases = [_case(title=f"Resolved fix {n}", state="resolved") for n in range(RESOLVED)]
    cases += [_case(title=f"Open fix {n}", state="remediating") for n in range(OPEN)]
    pairs = [(c, [CtemCaseIssue(case_id=c.id, source="opencti", external_id="vuln--1", open=True)]) for c in cases]
    reads: list[int] = []
    api.history_reads = reads

    async def _list(_db: Any, *, organization_id: Any, vertical: Any, **_options: Any) -> list[Any]:
        return list(pairs)

    real_positions = store.position_events_of

    async def _positions(db: Any, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[Any]]:
        reads.append(len(case_ids))
        return await real_positions(db, case_ids)

    monkeypatch.setattr(store, "list_cases", _list)
    monkeypatch.setattr(store, "position_events_of", _positions)
    api_module._ended_list_reads.clear()
    return api


async def test_an_open_page_of_25_holds_no_resolved_case_and_reads_bounded_history(many: Any) -> None:
    async with many.client as client:
        response = await client.get("/api/v1/ctem-cases", params={"scope": "open", "limit": 25, "offset": 0})
    assert response.status_code == 200
    body = response.json()
    assert len(body["cases"]) == 25
    assert {c["state"] for c in body["cases"]} == {"remediating"}
    assert body["total"] == OPEN
    assert body["chip_counts"]["open"] == OPEN
    assert body["chip_counts"]["all"] == OPEN + RESOLVED
    assert body["chip_counts"]["closed"] == RESOLVED
    # Every history read is of open cases only: the scoped rows (40), then the page (25).
    assert many.history_reads and max(many.history_reads) <= OPEN
    assert sum(many.history_reads) <= OPEN + 25


async def test_an_unknown_scope_or_filter_is_refused(many: Any) -> None:
    async with many.client as client:
        bad_scope = await client.get("/api/v1/ctem-cases", params={"scope": "nope"})
        bad_filter = await client.get("/api/v1/ctem-cases", params={"scope": "open", "f": "nope:1"})
    assert bad_scope.status_code == 422
    assert bad_filter.status_code == 422


async def test_without_scope_the_read_is_unchanged(many: Any) -> None:
    async with many.client as client:
        response = await client.get("/api/v1/ctem-cases", params={"limit": 5})
    body = response.json()
    assert response.status_code == 200
    assert "chip_counts" not in body
    assert body["total"] == OPEN + RESOLVED
