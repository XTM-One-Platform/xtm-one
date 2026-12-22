# SPDX-License-Identifier: Apache-2.0
"""A create that names targets stores exactly those targets (xtm-one #4583).

#2973 wrote the asked asset groups back over the ones OpenAEV's tag rules add
(TagRuleService.applyTagRuleToInjectCreation) only when the caller passed a
non-empty asset_group_ids: a create asked for 3 assets and no group kept the 2
tag-rule groups, one of them OS-wide, with no warning. Once the caller names at
least one target, both relations are exact: the asked lists (an empty one
included) are written back through the update route, which applies no tag rule,
and read back. With no target at all the tag-rule groups are kept and named.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools
from app.integrations.providers.openaev._common import extra_target_ids, inject_targets_line
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
A, B = "group-a", "group-b"
X, Y, Z = "asset-x", "asset-y", "asset-z"


class _Resp:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def json(self) -> dict[str, Any]:
        return self._data


class _OpenAEV:
    """Create adds the tag-rule groups to the asked ones; update stores what it gets."""

    def __init__(self, tag_rule_groups: list[str]) -> None:
        self.tag_rule_groups = tag_rule_groups
        self.calls: list[dict[str, Any]] = []
        self.stored: dict[str, Any] = {}

    async def __call__(
        self,
        client: Any,
        method: str,
        url: str,
        provider: str,
        action: str,
        *,
        headers: Any = None,
        json: dict[str, Any] | None = None,
        **kw: Any,
    ) -> tuple[_Resp, None]:
        self.calls.append({"method": method, "url": url, "json": json})
        if method == "post":
            body = dict(json or {})
            asked = list(body.get("inject_asset_groups") or [])
            groups = asked + [g for g in self.tag_rule_groups if g not in asked]
            self.stored = {
                **body,
                "inject_id": "i1",
                "inject_injector_contract": {"injector_contract_id": body["inject_injector_contract"]},
                "inject_asset_groups": [{"asset_group_id": g} for g in groups],
                "inject_assets": [{"asset_id": a} for a in body.get("inject_assets") or []],
                "inject_teams": [],
                "inject_tags": [],
            }
            return _Resp(self.stored), None
        if method == "get":
            return _Resp(self.stored), None
        body = dict(json or {})
        self.stored = {
            **self.stored,
            **body,
            "inject_asset_groups": [{"asset_group_id": g} for g in body.get("inject_asset_groups") or []],
            "inject_assets": [{"asset_id": a} for a in body.get("inject_assets") or []],
        }
        return _Resp(self.stored), None

    def puts(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == "put" and "/api/injector_contracts/" not in c["url"]]


async def _add(monkeypatch: pytest.MonkeyPatch, api: _OpenAEV, **extra: Any) -> str:
    from app.integrations.providers.openaev import core

    async def no_versions(*args: Any, **kw: Any) -> tuple[None, str]:
        return None, "HTTP 404"

    monkeypatch.setattr(core, "scoped_safe_request", api)
    monkeypatch.setattr(core, "_api", no_versions)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    args = {
        "scenario_id": "s1",
        "title": "Read-only check",
        "injector_contract_id": "c1",
        "content": '{"expectations": [{"expectation_type": "PREVENTION"}]}',
        **extra,
    }
    result = await executor.execute_tool(ToolCall(id="c", name="add_openaev_inject_to_scenario", arguments=args))
    assert not result.is_error, result.content
    return result.content


async def test_assets_only_removes_the_tag_rule_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([A, B])
    content = await _add(monkeypatch, api, asset_ids=[X, Y, Z])

    [put] = api.puts()
    assert put["url"].endswith("/api/scenarios/s1/injects/i1")
    assert put["json"]["inject_asset_groups"] == []
    assert put["json"]["inject_assets"] == [X, Y, Z]
    assert put["json"]["inject_title"] == "Read-only check"
    assert f"Targets stored: 0 asset group(s), 3 asset(s) [{X}, {Y}, {Z}]." in content
    assert f"Tag-rule targets removed to honour the asked targets: {A}, {B}" in content
    assert "Added by OpenAEV" not in content


async def test_keep_flag_keeps_and_names_the_tag_rule_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([A, B])
    content = await _add(monkeypatch, api, asset_ids=[X, Y, Z], keep_tag_rule_targets=True)

    assert api.puts() == []
    assert f"Targets stored: 2 asset group(s) [{A}, {B}], 3 asset(s)" in content
    assert f"Added by OpenAEV beyond those asked (tag rules of the scenario's tags): {A}, {B}." in content


async def test_groups_only_stores_the_asked_group_2973_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([B])
    content = await _add(monkeypatch, api, asset_group_ids=[A])

    [put] = api.puts()
    assert put["json"]["inject_asset_groups"] == [A]
    assert put["json"]["inject_assets"] == []
    assert f"Targets stored: 1 asset group(s) [{A}], 0 asset(s)." in content
    assert f"Tag-rule targets removed to honour the asked targets: {B}" in content


async def test_no_target_keeps_and_names_the_tag_rule_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([A, B])
    content = await _add(monkeypatch, api)

    assert api.puts() == []
    assert f"Targets stored: 2 asset group(s) [{A}, {B}], 0 asset(s)." in content
    assert (
        f"No target was asked: the asset groups OpenAEV's tag rules added are kept as the targets: {A}, {B}." in content
    )
    assert "Added by OpenAEV" not in content


def test_exact_makes_an_empty_relation_strict_once_a_target_is_asked() -> None:
    inject = {"inject_asset_groups": [{"asset_group_id": A}], "inject_assets": [{"asset_id": X}]}
    assert extra_target_ids(inject, [X], [], exact=True) == [A]
    assert extra_target_ids(inject, [], [A], exact=True) == [X]
    assert extra_target_ids(inject, [], [], exact=True) == []
    assert extra_target_ids(inject, [X], [], exact=False) == []
    assert f"Added by OpenAEV beyond those asked (tag rules of the scenario's tags): {A}." in inject_targets_line(
        inject, [X], [], exact=True
    )
