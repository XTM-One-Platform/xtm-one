# SPDX-License-Identifier: Apache-2.0
"""Find the injects that run a threat arsenal action (xtm-one #5728).

An agent retiring a dangerous action matched injects by title, so an inject
with an unrelated title that runs the action was silently missed. Two reads
now answer it by the action id: ``manage_openaev_threat_arsenal`` action
``usages`` (OpenAEV ``GET /api/threat_arsenals/{id}/usages``) and
``manage_openaev_inject`` ``list`` with ``injector_contract_id``, sent as the
``inject_injector_contract`` filter the OpenAEV inject list UI uses.
"""

from __future__ import annotations

import pytest

from app.integrations.providers.openaev import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
ACTION = "contract-dangerous"

_INJECTS = [
    {"inject_id": "i1", "inject_title": "Dump credentials", "inject_enabled": True, "contract": ACTION},
    {"inject_id": "i2", "inject_title": "Quarterly hygiene check", "inject_enabled": True, "contract": ACTION},
    {"inject_id": "i3", "inject_title": "Phishing mail", "inject_enabled": True, "contract": "contract-mail"},
]


class _Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class _Api:
    """A simulation holding three injects, two of them on ``ACTION``; OpenAEV filters by contract."""

    def __init__(self) -> None:
        self.bodies: list[dict] = []
        self.paths: list[str] = []

    async def __call__(self, base_url, headers, method, path, action, **kw):
        self.paths.append(path)
        if method == "get" and path == f"/api/threat_arsenals/{ACTION}/usages":
            return _Resp(
                {
                    "payload_usages": [
                        {
                            "usage_id": "i1",
                            "usage_type": "inject",
                            "usage_name": "Dump credentials",
                            "usage_scenario_id": "s1",
                            "usage_scenario_name": "Ransomware drill",
                        },
                        {
                            "usage_id": "i9",
                            "usage_type": "inject",
                            "usage_name": "Quarterly hygiene check",
                            "usage_scenario_id": "s2",
                            "usage_scenario_name": "Insider threat",
                        },
                    ],
                    "payload_usages_hidden_count": 1,
                }
            ), None
        if method == "get" and path == "/api/threat_arsenals/unused/usages":
            return _Resp({"payload_usages": [], "payload_usages_hidden_count": 0}), None
        if method == "get":  # the full read of a disabled row (#5478)
            return _Resp({"inject_id": path.rsplit("/", 1)[-1], "inject_description": ""}), None
        assert (method, path) == ("post", "/api/exercises/e1/injects/simple"), path
        body = kw["json"]
        self.bodies.append(body)
        rows = _INJECTS
        group = body.get("filterGroup")
        if group:
            (clause,) = group["filters"]
            assert clause["key"] == "inject_injector_contract" and clause["operator"] == "eq"
            rows = [r for r in rows if r["contract"] in clause["values"]]
        return _Resp({"content": rows, "totalElements": len(rows)}), None


async def _call(monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict) -> tuple[str, _Api]:
    from app.integrations.providers.openaev import injects, threat_arsenal

    api = _Api()
    monkeypatch.setattr(injects, "_api", api)
    monkeypatch.setattr(threat_arsenal, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))
    assert not result.is_error, result.content
    return result.content, api


async def test_usages_lists_every_scenario_inject_the_unrelated_title_included(monkeypatch) -> None:
    content, api = await _call(monkeypatch, "manage_openaev_threat_arsenal", {"action": "usages", "action_id": ACTION})
    assert api.paths == [f"/api/threat_arsenals/{ACTION}/usages"]
    lines = content.splitlines()
    assert lines[0] == f"3 usage(s) of the action {ACTION}:"
    assert "scenario inject i1 'Dump credentials', scenario Ransomware drill (s1)" in lines[1]
    assert "scenario inject i9 'Quarterly hygiene check', scenario Insider threat (s2)" in lines[2]
    assert "payload_usages_hidden_count=1" in lines[3]
    assert "injector_contract_id" in lines[-1] and "simulation" in lines[-1]


async def test_usages_says_when_nothing_runs_the_action(monkeypatch) -> None:
    content, _ = await _call(monkeypatch, "manage_openaev_threat_arsenal", {"action": "usages", "action_id": "unused"})
    assert content == "No scenario inject, atomic testing or scenario step uses the action unused."


async def test_usages_needs_the_action_id(monkeypatch) -> None:
    content, api = await _call(monkeypatch, "manage_openaev_threat_arsenal", {"action": "usages"})
    assert content == "action_id is required for action 'usages'."
    assert api.paths == []


async def test_list_with_the_contract_returns_exactly_the_injects_on_that_action(monkeypatch) -> None:
    content, api = await _call(
        monkeypatch,
        "manage_openaev_inject",
        {"action": "list", "scope": "simulation", "parent_id": "e1", "injector_contract_id": ACTION},
    )
    assert api.bodies[0]["filterGroup"] == {
        "mode": "and",
        "filters": [{"key": "inject_injector_contract", "operator": "eq", "values": [ACTION]}],
    }
    lines = content.splitlines()
    assert lines[0] == "Injects 1-2 of 2:"
    assert "(id: i1)" in lines[1] and "(id: i2)" in lines[2]
    assert "i3" not in content


async def test_list_with_a_contract_no_inject_runs_says_so(monkeypatch) -> None:
    content, _ = await _call(
        monkeypatch,
        "manage_openaev_inject",
        {"action": "list", "scope": "simulation", "parent_id": "e1", "injector_contract_id": "contract-none"},
    )
    assert content == "No injects run the action contract-none here."


async def test_list_without_the_contract_is_unchanged(monkeypatch) -> None:
    content, api = await _call(
        monkeypatch, "manage_openaev_inject", {"action": "list", "scope": "simulation", "parent_id": "e1"}
    )
    assert api.bodies == [{"page": 0, "size": 20}]
    assert content.splitlines()[0] == "Injects 1-3 of 3:"


def test_the_tool_descriptions_name_the_where_used_path() -> None:
    executor = CallableToolExecutor()
    tools = {t.name: t for t in build_tools(TOKEN, executor)}
    arsenal = tools["manage_openaev_threat_arsenal"]
    assert "usages" in arsenal.input_schema["properties"]["action"]["enum"]
    assert "simulations keep their own inject copies" in arsenal.description
    inject = tools["manage_openaev_inject"]
    assert "inject copies made at launch" in inject.description
    assert "'usages'" in inject.description
