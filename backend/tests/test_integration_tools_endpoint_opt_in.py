"""GET /integrations/{id}/tools lists a builder's opt-in tools (#5029).

The tool-scoping UI reads this endpoint. It used to build the OpenCTI catalog
without ``live_writes`` so ``apply_opencti_draft``, ``create_opencti_label`` and
``manage_opencti_label`` were never offered, although the scope validator
(``provider_tool_names``) accepts them. Both now read one catalog helper.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.api.v1 import integrations as integrations_api
from app.services import tool_scope_names
from app.services.tool_scope_names import (provider_catalog_definitions,
                                           provider_tool_names)

LIVE_WRITE_TOOLS = {"apply_opencti_draft", "create_opencti_label", "manage_opencti_label"}


async def _list(monkeypatch, provider: str) -> list[dict]:
    integration = SimpleNamespace(id="i-1", provider=provider)

    async def _groups(db, user_id):
        return []

    async def _integration(db, user_id, integration_id, group_ids, is_admin=False):
        return integration

    monkeypatch.setattr(integrations_api, "get_user_group_ids", _groups)
    monkeypatch.setattr(integrations_api, "get_user_integration", _integration)
    user = SimpleNamespace(id="u-1", is_admin=False)
    answer = await integrations_api.list_integration_tools("i-1", user=user, db=None)
    return answer["tools"]


@pytest.mark.asyncio
async def test_opencti_lists_the_live_writes_tools_flagged_opt_in(monkeypatch):
    tools = await _list(monkeypatch, "opencti")
    by_name = {tool["name"]: tool for tool in tools}

    assert set(by_name) >= LIVE_WRITE_TOOLS
    for name in LIVE_WRITE_TOOLS:
        assert by_name[name]["opt_in"] == "live_writes"
    # A default tool carries no opt-in flag.
    assert "opt_in" not in by_name["create_opencti_draft"]
    assert len(by_name) == len(tools)


@pytest.mark.asyncio
async def test_opencti_endpoint_names_equal_the_scope_validator_catalog(monkeypatch):
    tool_scope_names._CATALOG_CACHE.pop("opencti", None)
    tools = await _list(monkeypatch, "opencti")

    names = {tool["name"] for tool in tools}
    catalog = provider_catalog_definitions("opencti") or []
    aliases = {alias for d, _ in catalog for alias in (getattr(d, "aliases", None) or ())}
    assert names | aliases == set(provider_tool_names("opencti") or ())


@pytest.mark.asyncio
async def test_a_builder_without_the_opt_in_keyword_still_answers(monkeypatch):
    from app.services import integration_tools

    def _fixed(token, executor, refresh_fn=None):
        return [SimpleNamespace(name="only_tool", description="d", input_schema={}, aliases=())]

    monkeypatch.setitem(integration_tools.PROVIDER_TOOLS, "fixedsig", _fixed)
    tools = await _list(monkeypatch, "fixedsig")

    assert tools == [{"name": "only_tool", "description": "d", "input_schema": {}}]
