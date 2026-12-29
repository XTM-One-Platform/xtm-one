"""``list_ctem_cases`` filters by trigger path (#4208), as the REST list's ``signal_type`` does.

1. ``signal_type`` keeps the cases one of whose visible signals has one of those trigger paths
   (OR inside the filter); ``none`` keeps the cases with no visible signal; no filter lists all.
2. An unknown value is refused with the allowed values, nothing listed.
3. Paging runs over the filtered rows and ``matched`` is the filtered total before paging;
   ``counts`` stays the per-state count of every case the viewer sees.
4. The MCP read tool (#2911) offers the same property, with the same enum.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.models.ctem_case import CtemCaseIssue
from app.models.ctem_signal import TRIGGER_PATHS
from app.services.builtin_tools.ctem import ctem_mcp_read_tools
from app.services.ctem.cases import cases_store as store
from app.services.ctem.core import access as ctem_access
from app.services.ctem.reporting import cases_view as view_of
from tests.test_ctem_case_tools import _case, env  # noqa: F401 - fixture

#: Title of each seeded case -> the trigger paths of its visible signals.
_SEEDED: dict[str, list[str]] = {
    "exposure one": ["new_exposure"],
    "exposure two": ["control_decay", "new_exposure"],
    "decay": ["control_decay"],
    "no signal": [],
}


@pytest.fixture
def seeded(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    cases = [_case(title=title) for title in _SEEDED]

    async def _list(_db: object, *, organization_id: object, vertical: object) -> list[Any]:
        return [(c, [CtemCaseIssue(case_id=c.id, source="opencti", external_id="vuln--1", open=True)]) for c in cases]

    def _types(case: Any, _rows: Any, _view: Any) -> list[str]:
        return list(_SEEDED[case.title])

    monkeypatch.setattr(store, "list_cases", _list)
    monkeypatch.setattr(view_of, "signal_types", _types)
    return env


async def _titles(env: SimpleNamespace, **args: Any) -> list[str]:  # noqa: F811
    return sorted(row["title"] for row in json.loads(await env.call("list_ctem_cases", **args))["cases"])


async def test_one_trigger_path_lists_only_its_cases(seeded: SimpleNamespace) -> None:
    assert await _titles(seeded, signal_type=["new_exposure"]) == ["exposure one", "exposure two"]
    assert await _titles(seeded, signal_type=["control_decay"]) == ["decay", "exposure two"]


async def test_none_lists_the_cases_with_no_signal(seeded: SimpleNamespace) -> None:
    assert await _titles(seeded, signal_type=["none"]) == ["no signal"]


async def test_several_values_are_an_or(seeded: SimpleNamespace) -> None:
    assert await _titles(seeded, signal_type=["control_decay", "none"]) == ["decay", "exposure two", "no signal"]


async def test_no_filter_lists_every_case_unchanged(seeded: SimpleNamespace) -> None:
    assert await _titles(seeded) == sorted(_SEEDED)
    assert await _titles(seeded, signal_type=[]) == sorted(_SEEDED)


async def test_an_unknown_value_is_refused_with_the_allowed_values(seeded: SimpleNamespace) -> None:
    answer = await seeded.call("list_ctem_cases", signal_type=["new_exposure", "bogus"])
    assert answer.startswith("Unknown signal_type bogus:") and "Nothing was listed" in answer
    assert all(path in answer for path in TRIGGER_PATHS) and "or none" in answer


async def test_paging_runs_over_the_filtered_rows_and_matched_is_their_total(seeded: SimpleNamespace) -> None:
    first = json.loads(await seeded.call("list_ctem_cases", signal_type=["new_exposure"], limit=1, offset=0))
    second = json.loads(await seeded.call("list_ctem_cases", signal_type=["new_exposure"], limit=1, offset=1))
    past = json.loads(await seeded.call("list_ctem_cases", signal_type=["new_exposure"], limit=1, offset=2))
    assert first["matched"] == second["matched"] == past["matched"] == 2
    paged = sorted([first["cases"][0]["title"], second["cases"][0]["title"]])
    assert paged == ["exposure one", "exposure two"] and past["cases"] == []
    # The counts by state stay those of every case the viewer sees, as before.
    assert first["counts"]["new"] == len(_SEEDED)
    assert json.loads(await seeded.call("list_ctem_cases"))["matched"] == len(_SEEDED)


def _schema_property(definitions: list[Any]) -> dict[str, Any]:
    (listing,) = [d for d in definitions if d.name == "list_ctem_cases"]
    return listing.input_schema["properties"]["signal_type"]


def test_the_tool_schema_names_every_trigger_path_and_none(seeded: SimpleNamespace) -> None:
    prop = _schema_property(seeded.defs)
    assert prop["type"] == "array" and prop["items"]["enum"] == [*TRIGGER_PATHS, view_of.NO_SIGNAL_TYPE]


async def test_the_mcp_read_tool_offers_the_same_property(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)

    async def _level(_db: object, _user: object) -> str:
        return "view"

    monkeypatch.setattr(ctem_access, "level", _level)
    person = SimpleNamespace(id=uuid.uuid4(), is_active=True, is_admin=False, role="user")
    found = await ctem_mcp_read_tools(object(), person)
    assert found is not None
    assert _schema_property(found[0])["items"]["enum"] == [*TRIGGER_PATHS, "none"]
