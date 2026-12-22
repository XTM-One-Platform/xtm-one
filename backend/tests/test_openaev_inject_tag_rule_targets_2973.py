# SPDX-License-Identifier: Apache-2.0
"""add_openaev_inject_to_scenario honours the caller's targets (xtm-one #2973).

OpenAEV adds the asset groups of the tag rules matching a scenario's tags to a
created inject (TagRuleService.applyTagRuleToInjectCreation), so an inject asked
for one group was stored with four and the answer said nothing. The tool now
writes the asked lists back through the update route (which applies no tag
rule), reads the answer back and names what it removed; keep_tag_rule_targets
keeps OpenAEV's targets and flags them.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools
from app.integrations.providers.openaev._common import extra_target_ids, inject_targets_line
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
A, B, C, D = "group-a", "group-b", "group-c", "group-d"


class _Resp:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def json(self) -> dict[str, Any]:
        return self._data


def _groups(*ids: str) -> list[dict[str, str]]:
    return [{"asset_group_id": g} for g in ids]


class _OpenAEV:
    """Create applies the tag rule groups; update stores exactly what it gets."""

    def __init__(self, tag_rule_groups: list[str], put_groups: list[str] | None = None) -> None:
        self.tag_rule_groups = tag_rule_groups
        self.put_groups = put_groups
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
            merged = asked + [g for g in self.tag_rule_groups if g not in asked]
            self.stored = {
                **body,
                "inject_id": "i1",
                "inject_injector_contract": {"injector_contract_id": body["inject_injector_contract"]},
                "inject_asset_groups": _groups(*merged),
                "inject_assets": [],
                "inject_teams": [],
                "inject_tags": [],
            }
            return _Resp(self.stored), None
        if method == "get":
            return _Resp(self.stored), None
        body = dict(json or {})
        groups = self.put_groups if self.put_groups is not None else body.get("inject_asset_groups") or []
        self.stored = {**self.stored, **body, "inject_asset_groups": _groups(*groups)}
        return _Resp(self.stored), None


def _inject_reads_and_writes(api: _OpenAEV) -> list[str]:
    """The inject reads and updates, without the contract read of the cleanup check (#4108)."""
    return [
        c["method"] for c in api.calls if c["method"] in ("get", "put") and "/api/injector_contracts/" not in c["url"]
    ]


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
        "title": "PowerShell",
        "injector_contract_id": "c1",
        "content": '{"expectations": [{"expectation_type": "PREVENTION"}]}',
        **extra,
    }
    result = await executor.execute_tool(ToolCall(id="c", name="add_openaev_inject_to_scenario", arguments=args))
    assert not result.is_error, result.content
    return result.content


async def test_tag_rule_groups_are_removed_and_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([B, C, D])
    content = await _add(monkeypatch, api, asset_group_ids=[A])
    puts = [c for c in api.calls if c["method"] == "put"]
    assert len(puts) == 1
    assert puts[0]["url"].endswith("/api/scenarios/s1/injects/i1")
    assert puts[0]["json"]["inject_asset_groups"] == [A]
    assert puts[0]["json"]["inject_title"] == "PowerShell"
    assert f"Targets stored: 1 asset group(s) [{A}], 0 asset(s)." in content
    assert f"Tag-rule targets removed to honour the asked targets: {B}, {C}, {D}" in content


async def test_keep_tag_rule_targets_writes_nothing_and_flags_them(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([B, C, D])
    content = await _add(monkeypatch, api, asset_group_ids=[A], keep_tag_rule_targets=True)
    assert _inject_reads_and_writes(api) == []
    assert "Targets stored: 4 asset group(s)" in content
    assert f"Added by OpenAEV beyond those asked (tag rules of the scenario's tags): {B}, {C}, {D}." in content


async def test_no_asked_groups_keeps_the_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([B, C])
    content = await _add(monkeypatch, api)
    assert _inject_reads_and_writes(api) == []
    assert "Targets stored: 2 asset group(s)" in content
    assert "Added by OpenAEV" not in content


async def test_an_update_that_still_widens_is_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV([B], put_groups=[A, B])
    content = await _add(monkeypatch, api, asset_group_ids=[A])
    assert "Warning: OpenAEV's tag rules added group-b" in content
    assert "the update still stores them" in content


def test_extra_ids_only_against_a_non_empty_asked_list() -> None:
    inject = {"inject_asset_groups": _groups(A, B), "inject_assets": [{"asset_id": "x"}]}
    assert extra_target_ids(inject, None, [A]) == [B]
    assert extra_target_ids(inject, ["y"], None) == ["x"]
    assert extra_target_ids(inject, [], []) == []
    assert extra_target_ids("not an object", ["y"], [A]) == []
    assert "Added by OpenAEV" not in inject_targets_line(inject)
