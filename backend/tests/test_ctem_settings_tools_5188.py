"""#5188: the CTEM settings and inventory summary reads, and the pointer of a moved category.

``get_ctem_signals_settings``, ``get_ctem_cases_settings`` and
``get_inventory_summary`` read for the person the turn acts for with the read
right of the CTEM pages; a refusal reads nothing. A former ``get_organization``
inventory or CTEM category names the tool that answers it now.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.core.config import settings
from app.services import organizations
from app.services.builtin_tools import ctem_settings
from app.services.builtin_tools.ctem import _names
from app.services.builtin_tools.ctem_settings import (
    CASES_FIELDS,
    CASES_SETTINGS_TOOL,
    INVENTORY_SUMMARY_TOOL,
    SIGNALS_FIELDS,
    SIGNALS_SETTINGS_TOOL,
    build_ctem_settings_tools,
)
from app.services.ctem.core import access as ctem_access
from app.services.organization import profile as oc
from app.services.organization.profile import OrganizationProfile

ORG = uuid.uuid4()


class _Db:
    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(refusal=None, reads=0)

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    async def _refusal(_db: Any, _user: Any, *, write: bool) -> Any:
        assert write is False
        return state.refusal

    async def _profile(_db: Any, _org: Any) -> Any:
        state.reads += 1
        return None, OrganizationProfile(owned_domains=["example.org"], case_default_owner="a@example.org")

    monkeypatch.setattr(database, "async_session", lambda: _Db())
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(ctem_access, "refusal", _refusal)
    monkeypatch.setattr(oc, "current_profile", _profile)
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")

    from app.services.organization import pirs as organization_pirs

    async def _pirs(_db: Any) -> list[Any]:
        return []

    monkeypatch.setattr(organization_pirs, "list_rows", _pirs)

    from app.services.ctem.ticketing import ticket_behaviors as tb

    async def _behaviors(_db: Any, _org: Any) -> list[Any]:
        return []

    monkeypatch.setattr(tb, "rows", _behaviors)
    return state


def _handler(name: str) -> Any:
    _defs, executor = build_ctem_settings_tools(user_id=str(uuid.uuid4()))
    return executor.handler(name)


async def test_the_signals_settings_answer_their_fields_and_the_intelligence_policy(world: SimpleNamespace) -> None:
    out = json.loads(await _handler(SIGNALS_SETTINGS_TOOL)())
    assert set(SIGNALS_FIELDS) <= set(out)
    assert out["owned_domains"] == ["example.org"]
    assert out["intelligence_policy"] == {"total": 0, "pirs": []}


async def test_the_cases_settings_answer_their_fields(world: SimpleNamespace) -> None:
    out = json.loads(await _handler(CASES_SETTINGS_TOOL)())
    # #5258: the ticket behaviours ride along, the Default first (none stored here).
    assert set(out) == {*CASES_FIELDS, "ticket_behaviors"} and out["ticket_behaviors"] == []
    assert out["case_default_owner"] == "a@example.org"


async def test_a_person_without_the_ctem_read_right_is_refused_and_nothing_is_read(world: SimpleNamespace) -> None:
    world.refusal = "You have no CTEM right."
    for name in (SIGNALS_SETTINGS_TOOL, CASES_SETTINGS_TOOL, INVENTORY_SUMMARY_TOOL):
        assert (await _handler(name)()).startswith("Refused: You have no CTEM right.")
    assert world.reads == 0


async def test_the_inventory_summary_counts_and_lists_the_syncs(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.inventory import asset_records as records
    from app.services.inventory import query as inventory_query
    from app.services.inventory import sync as osync

    async def _sizes(_db: Any, _org: Any) -> dict[str, int]:
        return {"assets_exposure": 7, "asset_groups": 2, "software": 3}

    async def _facets(_db: Any, _org: Any) -> dict[str, Any]:
        return {"category": {"host": 7}, "criticality": {"high": 1}, "internet_facing": {"True": 2}, "total": 9}

    async def _breakdowns(_db: Any, _org: Any) -> dict[str, Any]:
        return {"category": {"host": 5, "web_application": 2}, "criticality": {"high": 7}, "internet_facing": {}}

    async def _syncs(_db: Any) -> list[Any]:
        return [
            SimpleNamespace(
                id=uuid.uuid4(),
                section="assets_exposure",
                source="intune",
                direction="inbound",
                enabled=True,
                last_run_at=None,
                last_result={"status": "ok"},
            )
        ]

    monkeypatch.setattr(oc, "agent_list_counts", _sizes)
    monkeypatch.setattr(records, "counts", _facets)
    monkeypatch.setattr(inventory_query, "asset_breakdowns", _breakdowns)
    monkeypatch.setattr(osync, "all_syncs", _syncs)
    out = json.loads(await _handler(INVENTORY_SUMMARY_TOOL)())
    assert (out["assets"], out["asset_records"], out["asset_groups"], out["software"]) == (7, 9, 2, 3)
    # #5424: the breakdowns are distinct assets; the record facet keeps an explicit name.
    assert out["by_category"] == {"host": 5, "web_application": 2}
    assert out["by_criticality"] == {"high": 7} and out["by_category_records"] == {"host": 7}
    assert "distinct assets" in out["note"]
    assert out["syncs"][0]["source"] == "intune" and out["syncs"][0]["last_status"] == "ok"


def test_no_deprecated_category_pointer_is_left() -> None:
    # #5331: no legacy, a moved category is refused like an unknown one, no pointer answered.
    assert not hasattr(ctem_settings, "MOVED_CATEGORIES")
    assert not hasattr(ctem_settings, "moved_category_line")


def test_each_tile_serves_its_settings_read() -> None:
    # #5222: signals settings on the signals tile, cases settings on ctem, the summary on inventory.
    from app.services.builtin_tools.ctem import cases_tool_names, signals_tool_names
    from app.services.builtin_tools.inventory_tile import inventory_tool_names

    assert SIGNALS_SETTINGS_TOOL in signals_tool_names()
    assert CASES_SETTINGS_TOOL in cases_tool_names()
    assert INVENTORY_SUMMARY_TOOL in inventory_tool_names()
    assert INVENTORY_SUMMARY_TOOL not in _names()
