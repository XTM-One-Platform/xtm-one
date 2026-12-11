"""A placeholder moved onto a real action is named after it (#3364).

OpenAEV builds a scenario from a security coverage with one disabled
placeholder per technique no payload covers ("[T1572] Placeholder - Windows
x86_64"). Once the CTEM loop authors the action and moves the placeholder onto
it ('replace', or 'update' to another version), the inject is named
"[T1572] <label>" after the contract and its description says what covers it.
Its enabled state is the stored one (a placeholder is disabled) unless the
caller passes ``enabled`` (#4822). A title the caller passes, and any inject
that is not a placeholder, are left alone.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"

PLACEHOLDER = {
    "inject_id": "i1",
    "inject_title": "[T1572] Placeholder - Windows x86_64",
    "inject_description": "This placeholder is disabled because the Attack Pattern T1572 is currently not covered.",
    "inject_injector_contract": {"injector_contract_id": "c-manual"},
    "inject_content": {},
    "inject_depends_duration": 0,
    "inject_enabled": False,
    "inject_all_teams": False,
    "inject_teams": [],
    "inject_assets": [],
    "inject_asset_groups": [{"asset_group_id": "g1"}],
    "inject_tags": [],
    "inject_depends_on": [],
}

CONTRACT = {
    "injector_contract_id": "c-new",
    "injector_contract_labels": {"en": "Protocol tunneling over DNS (Windows)"},
    "injector_contract_content": json.dumps({"fields": [{"key": "expectations"}]}),
}


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _Api:
    def __init__(self, stored: dict[str, Any], contract: dict[str, Any] | None = CONTRACT) -> None:
        self.stored = stored
        self.contract = contract
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, base_url, headers, method, path, action, *, json=None, params=None, **kw):
        self.calls.append({"method": method, "path": path, "json": json})
        if method == "get" and path.endswith("/versions"):
            return _Resp([{"payload_action_id": "c-manual"}, {"payload_action_id": "c-new"}]), None
        if method == "get" and path.startswith("/api/injector_contracts/"):
            if self.contract is None:
                return None, "OpenAEV error (HTTP 404)"
            return _Resp(self.contract), None
        if method == "get" and path == "/api/scenarios/s1/injects":
            return _Resp([self.stored]), None
        if method == "get" and path == "/api/scenarios/s1/injects/i1":
            return _Resp(self.stored), None
        if method == "post" and path == "/api/scenarios/s1/injects":
            return _Resp({"inject_id": "i2", "inject_title": json["inject_title"]}), None
        if method == "put" and path == "/api/scenarios/s1/injects/i1":
            return _Resp({"inject_id": "i1", "inject_title": json["inject_title"]}), None
        return _Resp({}), None

    def of(self, method: str, suffix: str = "") -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == method and c["path"].endswith(suffix)]


async def _run(monkeypatch: pytest.MonkeyPatch, api: _Api, **arguments: Any) -> str:
    from app.integrations.providers.openaev import injects

    monkeypatch.setattr(injects, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c", name="manage_openaev_inject", arguments={"scope": "scenario", "parent_id": "s1", **arguments})
    )
    assert not result.is_error, result.content
    return result.content


@pytest.mark.asyncio
async def test_replace_names_the_placeholder_after_its_action_and_keeps_it_disabled(monkeypatch):
    api = _Api(PLACEHOLDER)
    content = await _run(monkeypatch, api, action="replace", inject_id="i1", injector_contract_id="c-new")

    [create] = api.of("post", "/api/scenarios/s1/injects")
    body = create["json"]
    assert body["inject_title"] == "[T1572] Protocol tunneling over DNS (Windows)"
    assert body["inject_description"] == "Covers T1572 with the action Protocol tunneling over DNS (Windows)."
    assert body["inject_enabled"] is False
    assert body["inject_asset_groups"] == ["g1"]
    assert "Placeholder" not in content
    assert "named after the action that covers it" in content
    assert "New inject i2 is disabled" in content


@pytest.mark.asyncio
async def test_update_to_another_version_names_the_placeholder_too(monkeypatch):
    api = _Api(PLACEHOLDER)
    await _run(monkeypatch, api, action="update", inject_id="i1", injector_contract_id="c-new")

    [put] = api.of("put", "/api/scenarios/s1/injects/i1")
    assert put["json"]["inject_title"] == "[T1572] Protocol tunneling over DNS (Windows)"
    assert put["json"]["inject_enabled"] is False


@pytest.mark.asyncio
async def test_replace_with_enabled_true_enables_the_new_inject(monkeypatch):
    api = _Api(PLACEHOLDER)
    content = await _run(
        monkeypatch, api, action="replace", inject_id="i1", injector_contract_id="c-new", enabled=True
    )

    [create] = api.of("post", "/api/scenarios/s1/injects")
    assert create["json"]["inject_enabled"] is True
    assert create["json"]["inject_title"] == "[T1572] Protocol tunneling over DNS (Windows)"
    assert "New inject i2 is enabled." in content


@pytest.mark.asyncio
async def test_replacing_an_enabled_inject_keeps_it_enabled(monkeypatch):
    stored = {**PLACEHOLDER, "inject_title": "Wi-Fi harvest", "inject_enabled": True}
    api = _Api(stored)
    content = await _run(monkeypatch, api, action="replace", inject_id="i1", injector_contract_id="c-new")

    [create] = api.of("post", "/api/scenarios/s1/injects")
    assert create["json"]["inject_enabled"] is True
    assert "New inject i2 is enabled." in content


def test_the_tool_documents_enabled_for_replace():
    [tool] = [t for t in build_tools(TOKEN, CallableToolExecutor()) if t.name == "manage_openaev_inject"]
    assert "enabled state unless enabled is passed" in tool.description
    enabled = tool.input_schema["properties"]["enabled"]["description"]
    assert "replace" in enabled
    assert "update" in enabled


@pytest.mark.asyncio
async def test_a_title_and_enabled_flag_the_caller_passes_win(monkeypatch):
    api = _Api(PLACEHOLDER)
    await _run(
        monkeypatch,
        api,
        action="replace",
        inject_id="i1",
        injector_contract_id="c-new",
        title="DNS tunnel",
        enabled=False,
    )

    [create] = api.of("post", "/api/scenarios/s1/injects")
    assert create["json"]["inject_title"] == "DNS tunnel"
    assert create["json"]["inject_enabled"] is False


@pytest.mark.asyncio
async def test_an_inject_that_is_not_a_placeholder_keeps_its_title(monkeypatch):
    stored = {**PLACEHOLDER, "inject_title": "Wi-Fi harvest", "inject_enabled": True}
    api = _Api(stored)
    content = await _run(monkeypatch, api, action="replace", inject_id="i1", injector_contract_id="c-new")

    [create] = api.of("post", "/api/scenarios/s1/injects")
    assert create["json"]["inject_title"] == "Wi-Fi harvest"
    assert create["json"]["inject_description"] == PLACEHOLDER["inject_description"]
    assert "same title, description" in content


@pytest.mark.asyncio
async def test_an_unreadable_contract_label_leaves_the_placeholder_as_stored(monkeypatch):
    api = _Api(PLACEHOLDER, contract=None)
    await _run(monkeypatch, api, action="replace", inject_id="i1", injector_contract_id="c-new")

    [create] = api.of("post", "/api/scenarios/s1/injects")
    assert create["json"]["inject_title"] == PLACEHOLDER["inject_title"]


@pytest.mark.asyncio
async def test_a_vulnerability_placeholder_is_named_too(monkeypatch):
    stored = {**PLACEHOLDER, "inject_title": "[CVE-2024-3400] Placeholder"}
    api = _Api(stored)
    await _run(monkeypatch, api, action="replace", inject_id="i1", injector_contract_id="c-new")

    [create] = api.of("post", "/api/scenarios/s1/injects")
    assert create["json"]["inject_title"] == "[CVE-2024-3400] Protocol tunneling over DNS (Windows)"
