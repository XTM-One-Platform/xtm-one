# SPDX-License-Identifier: Apache-2.0

"""#5204: the case list sorts the whole filtered set before the page, and the asset findings reads need a CTEM right."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.v1 import ctem_cases as route
from app.api.v1 import organization_profile as org_route


def _row(title: str, state: str, priority: str, due: str | None) -> dict[str, Any]:
    return {"title": title, "state": state, "priority": priority, "due_at": due}


ROWS = [
    _row("beta", "remediating", "low", "2026-12-20"),
    _row("Alpha", "new", "critical", None),
    _row("gamma", "validating", "high", "2026-12-15"),
]


def test_cases_sort_by_title_priority_state_and_due_with_undated_last() -> None:
    assert [r["title"] for r in route.sort_rows(ROWS, "title", "asc")] == ["Alpha", "beta", "gamma"]
    assert [r["title"] for r in route.sort_rows(ROWS, "title", "desc")] == ["gamma", "beta", "Alpha"]
    assert [r["priority"] for r in route.sort_rows(ROWS, "priority", "asc")] == ["critical", "high", "low"]
    assert [r["state"] for r in route.sort_rows(ROWS, "state", "asc")] == ["new", "remediating", "validating"]
    assert [r["title"] for r in route.sort_rows(ROWS, "due", "asc")] == ["gamma", "beta", "Alpha"]
    assert [r["title"] for r in route.sort_rows(ROWS, "due", "desc")] == ["beta", "gamma", "Alpha"]


def test_cases_search_keeps_the_titles_holding_the_text_folded() -> None:
    assert [r["title"] for r in route.search_rows(ROWS, "  ALPHA ")] == ["Alpha"]
    assert route.search_rows(ROWS, "") == ROWS
    assert route.search_rows(ROWS, "zeta") == []


def test_list_filters_with_a_group_differ_from_the_same_filters_without() -> None:
    base: dict[str, Any] = {
        "organization_id": uuid.uuid4(),
        "user_id": "u",
        "vertical": "it",
        "include_demo": False,
        "state": None,
        "owner_user_id": None,
        "priority": None,
        "asset": None,
        "primary_asset": None,
        "signal_types": (),
    }
    plain = route._ListFilters(**base)
    grouped = route._ListFilters(**base, assets=(("a-1", "srv-1"),), open_only=True)
    assert plain != grouped and plain.assets is None and not plain.open_only


async def test_the_asset_findings_read_refuses_a_user_without_a_ctem_right(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import exposure_findings as findings_route
    from app.services.ctem.core import access as ctem_access

    async def refuse(_db: Any, _user: Any, *, write: bool) -> str | None:
        return "no CTEM right"

    monkeypatch.setattr(ctem_access, "refusal", refuse)
    monkeypatch.setattr(findings_route, "_require_xtm_one", lambda: None)
    with pytest.raises(HTTPException) as caught:
        await org_route._findings_reader(object(), object())  # type: ignore[arg-type]
    assert caught.value.status_code == 403
