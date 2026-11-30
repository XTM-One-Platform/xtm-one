# SPDX-License-Identifier: Apache-2.0
"""manage_openaev_inject create and replace honour the caller's targets (xtm-one #3101).

OpenAEV adds the asset groups of the tag rules matching a scenario's tags to a
created inject (TagRuleService.applyTagRuleToInjectCreation). #2973 wrote the
asked lists back for add_openaev_inject_to_scenario only; the 'create' and
'replace' actions of manage_openaev_inject create an inject too, so they now
share the same write-back (honour_asked_targets): the update route applies no
tag rule, the answer is read back and what was removed is named.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
A, B, C, D = "group-a", "group-b", "group-c", "group-d"


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


def _groups(*ids: str) -> list[dict[str, str]]:
    return [{"asset_group_id": g} for g in ids]


OLD = {
    "inject_id": "i1",
    "inject_title": "Validation",
    "inject_injector_contract": {"injector_contract_id": "c-old"},
    "inject_content": {"expectations": [{"expectation_type": "PREVENTION"}]},
    "inject_teams": [],
    "inject_assets": [],
    "inject_asset_groups": _groups(A),
    "inject_tags": [],
}


class _OpenAEV:
    """Create applies the tag rule groups; update stores exactly what it gets."""

    def __init__(self, tag_rule_groups: list[str], fail_put: bool = False) -> None:
        self.tag_rule_groups = tag_rule_groups
        self.fail_put = fail_put
        self.calls: list[dict[str, Any]] = []
        self.created: dict[str, Any] = {}

    async def __call__(self, base_url, headers, method, path, action, *, json=None, params=None, **kw):
        self.calls.append({"method": method, "path": path, "json": json})
        if method == "get" and path.startswith("/api/injector_contracts/"):
            return _Resp({"injector_contract_id": "c-new", "injector_contract_content": "{}"}), None
        if method == "get" and path == "/api/scenarios/s1/injects":
            return _Resp([OLD]), None
        if method == "get" and path == "/api/scenarios/s1/injects/i1":
            return _Resp(OLD), None
        if method == "post" and path == "/api/scenarios/s1/injects":
            body = dict(json or {})
            asked = list(body.get("inject_asset_groups") or [])
            merged = asked + [g for g in self.tag_rule_groups if g not in asked]
            self.created = {
                **body,
                "inject_id": "i2",
                "inject_injector_contract": {"injector_contract_id": body["inject_injector_contract"]},
                "inject_asset_groups": _groups(*merged),
                "inject_assets": [],
                "inject_teams": [],
                "inject_tags": [],
            }
            return _Resp(self.created), None
        if method == "get" and path == "/api/scenarios/s1/injects/i2":
            return _Resp(self.created), None
        if method == "put" and path == "/api/scenarios/s1/injects/i2":
            if self.fail_put:
                return None, "OpenAEV error (HTTP 400): refused"
            body = dict(json or {})
            self.created = {**self.created, **body, "inject_asset_groups": _groups(*body["inject_asset_groups"])}
            return _Resp(self.created), None
        return _Resp({}), None

    def of(self, method: str, suffix: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == method and c["path"].endswith(suffix)]


async def _run(monkeypatch: pytest.MonkeyPatch, api: _OpenAEV, **arguments: Any) -> str:
    from app.integrations.providers.openaev import injects

    monkeypatch.setattr(injects, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c", name="manage_openaev_inject", arguments={"scope": "scenario", "parent_id": "s1", **arguments})
    )
    assert not result.is_error, result.content
    return result.content


def _create(**extra: Any) -> dict[str, Any]:
    return {"action": "create", "title": "Validation", "injector_contract_id": "c-new", **extra}


@pytest.mark.asyncio
async def test_create_writes_the_asked_group_back_over_the_tag_rules(monkeypatch):
    api = _OpenAEV([B, C, D])
    content = await _run(monkeypatch, api, **_create(asset_group_ids=[A]))

    [put] = api.of("put", "/injects/i2")
    assert put["json"]["inject_asset_groups"] == [A]
    assert put["json"]["inject_title"] == "Validation"
    assert f"Targets stored: 1 asset group(s) [{A}], 0 asset(s)." in content
    assert f"Tag-rule targets removed to honour the asked targets: {B}, {C}, {D}" in content


@pytest.mark.asyncio
async def test_replace_keeps_the_old_inject_targets(monkeypatch):
    api = _OpenAEV([B, C, D])
    content = await _run(monkeypatch, api, action="replace", inject_id="i1", injector_contract_id="c-new")

    [create] = api.of("post", "/api/scenarios/s1/injects")
    assert create["json"]["inject_asset_groups"] == [A]
    [put] = api.of("put", "/injects/i2")
    assert put["json"]["inject_asset_groups"] == [A]
    assert f"Targets stored: 1 asset group(s) [{A}], 0 asset(s)." in content
    assert f"Tag-rule targets removed to honour the asked targets: {B}, {C}, {D}" in content


@pytest.mark.asyncio
async def test_replace_with_explicit_groups_stores_them(monkeypatch):
    api = _OpenAEV([B, C, D])
    content = await _run(
        monkeypatch, api, action="replace", inject_id="i1", injector_contract_id="c-new", asset_group_ids=[A]
    )

    [put] = api.of("put", "/injects/i2")
    assert put["json"]["inject_asset_groups"] == [A]
    assert f"Targets stored: 1 asset group(s) [{A}], 0 asset(s)." in content


@pytest.mark.asyncio
async def test_keep_tag_rule_targets_writes_nothing_and_flags_them(monkeypatch):
    api = _OpenAEV([B, C, D])
    content = await _run(monkeypatch, api, **_create(asset_group_ids=[A], keep_tag_rule_targets=True))

    assert api.of("put", "/injects/i2") == []
    assert "Targets stored: 4 asset group(s)" in content
    assert f"Added by OpenAEV beyond those asked (tag rules of the scenario's tags): {B}, {C}, {D}." in content


@pytest.mark.asyncio
async def test_no_asked_targets_keeps_the_behaviour(monkeypatch):
    api = _OpenAEV([B, C])
    content = await _run(monkeypatch, api, **_create())

    assert api.of("put", "/injects/i2") == [] and api.of("get", "/injects/i2") == []
    assert "Targets stored: 2 asset group(s)" in content
    assert "Added by OpenAEV" not in content


@pytest.mark.asyncio
async def test_a_failed_write_back_is_a_warning_naming_the_ids(monkeypatch):
    api = _OpenAEV([B, C], fail_put=True)
    content = await _run(monkeypatch, api, **_create(asset_group_ids=[A]))

    assert f"Warning: OpenAEV's tag rules added {B}, {C}" in content
    assert "the update failed" in content
    assert f"Added by OpenAEV beyond those asked (tag rules of the scenario's tags): {B}, {C}." in content


def test_the_schema_offers_the_keep_flag():
    executor = CallableToolExecutor()
    [tool] = [t for t in build_tools(TOKEN, executor) if t.name == "manage_openaev_inject"]

    assert tool.input_schema["properties"]["keep_tag_rule_targets"]["default"] is False
