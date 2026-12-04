"""An inject moves to a forked payload through 'replace', never 'update' (#3075).

OpenAEV moves a payload-backed scenario inject only to another version of the
same payload (ScenarioInjectService.changePayloadVersion ->
PayloadVersionService.refuseUnlessOtherVersion). A fork has a new payload
identity, so the update is refused with "This is not another version of the
payload". The tool refuses it before the PUT, with the way to do it, and
'replace' rebuilds the inject on the new contract.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"

STORED = {
    "inject_id": "i1",
    "inject_title": "Wi-Fi harvest",
    "inject_description": "Harvest saved Wi-Fi keys",
    "inject_injector_contract": {"injector_contract_id": "c-old"},
    "inject_injector": "inj1",
    "inject_content": {"obfuscator": "plain", "stale_key": "x", "expectations": [{"expectation_type": "DETECTION"}]},
    "inject_depends_duration": 120,
    "inject_enabled": True,
    "inject_all_teams": False,
    "inject_teams": [{"team_id": "t1"}],
    "inject_assets": [{"asset_id": "a1"}],
    "inject_asset_groups": [{"asset_group_id": "g1"}],
    "inject_tags": [{"tag_id": "tag1"}],
    "inject_depends_on": [
        {
            "dependency_relationship": {"inject_parent_id": "p1", "inject_children_id": "i1"},
            "dependency_condition": None,
        }
    ],
}

CHILD = {
    "inject_id": "k1",
    "inject_title": "Exfiltrate",
    "inject_injector_contract": {"injector_contract_id": "c-k"},
    "inject_teams": [],
    "inject_assets": [],
    "inject_asset_groups": [],
    "inject_tags": [],
    "inject_depends_on": [
        {
            "dependency_relationship": {"inject_parent_id": "i1", "inject_children_id": "k1"},
            "dependency_condition": {"mode": "and", "conditions": []},
        }
    ],
}

UNRELATED = {
    "inject_id": "u1",
    "inject_title": "Recon",
    "inject_depends_on": [],
}

#: The versions of the payload contract c-old runs: c-v2 is another version.
VERSIONS = [
    {"payload_id": "pv2", "payload_action_id": "c-v2", "payload_version": "2.0.0", "payload_revoked": False},
    {"payload_id": "pv1", "payload_action_id": "c-old", "payload_version": "1.0.0", "payload_revoked": False},
]

FORK_CONTRACT = {
    "injector_contract_id": "c-fork",
    "injector_contract_content": json.dumps({"fields": [{"key": "obfuscator"}, {"key": "expectations"}]}),
}


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _Api:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, base_url, headers, method, path, action, *, json=None, params=None, **kw):
        self.calls.append({"method": method, "path": path, "json": json})
        if method == "get" and path.endswith("/versions"):
            return _Resp(VERSIONS), None
        if method == "get" and path.startswith("/api/injector_contracts/"):
            return _Resp(FORK_CONTRACT), None
        if method == "get" and path == "/api/scenarios/s1/injects":
            return _Resp([STORED, CHILD, UNRELATED]), None
        if method == "get" and path == "/api/scenarios/s1/injects/i1":
            return _Resp(STORED), None
        if method == "get" and path == "/api/scenarios/s1/injects/k1":
            return _Resp(CHILD), None
        if method == "post" and path == "/api/scenarios/s1/injects":
            return _Resp({"inject_id": "i2", "inject_title": json["inject_title"]}), None
        if method == "put" and path.endswith("/injects/i1"):
            return _Resp({"inject_id": "i1", "inject_title": "Wi-Fi harvest"}), None
        return _Resp({}), None

    def of(self, method: str, suffix: str = "") -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == method and c["path"].endswith(suffix)]


async def _run(monkeypatch: pytest.MonkeyPatch, **arguments: Any) -> tuple[_Api, str]:
    from app.integrations.providers.openaev import injects

    api = _Api()
    monkeypatch.setattr(injects, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c", name="manage_openaev_inject", arguments={"scope": "scenario", "parent_id": "s1", **arguments})
    )
    assert not result.is_error, result.content
    return api, result.content


@pytest.mark.asyncio
async def test_update_to_a_fork_is_refused_before_the_put(monkeypatch):
    api, content = await _run(monkeypatch, action="update", inject_id="i1", injector_contract_id="c-fork")

    assert "not another version of that payload" in content
    assert "'replace'" in content
    assert "Nothing was written" in content
    assert api.of("put") == []


@pytest.mark.asyncio
async def test_update_to_another_version_is_sent_as_today(monkeypatch):
    api, content = await _run(monkeypatch, action="update", inject_id="i1", injector_contract_id="c-v2")

    [put] = api.of("put")
    assert put["json"]["inject_injector_contract"] == "c-v2"
    assert "Updated inject" in content


@pytest.mark.asyncio
async def test_update_without_a_contract_change_reads_no_versions(monkeypatch):
    api, _ = await _run(monkeypatch, action="update", inject_id="i1", title="Renamed")

    assert api.of("get", "/versions") == []
    assert len(api.of("put")) == 1


@pytest.mark.asyncio
async def test_an_unreadable_version_list_leaves_the_rule_to_openaev(monkeypatch):
    from app.integrations.providers.openaev import injects

    api = _Api()

    async def no_versions(base_url, headers, method, path, action, **kw):
        if path.endswith("/versions"):
            api.calls.append({"method": method, "path": path, "json": None})
            return None, "OpenAEV error (HTTP 404): This action has no payload"
        return await api(base_url, headers, method, path, action, **kw)

    monkeypatch.setattr(injects, "_api", no_versions)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="c",
            name="manage_openaev_inject",
            arguments={"action": "update", "parent_id": "s1", "inject_id": "i1", "injector_contract_id": "c-other"},
        )
    )
    assert "Updated inject" in result.content
    assert len(api.of("put")) == 1


@pytest.mark.asyncio
async def test_replace_rebuilds_the_inject_rewires_children_and_disables_the_old(monkeypatch):
    api, content = await _run(monkeypatch, action="replace", inject_id="i1", injector_contract_id="c-fork")

    [create] = api.of("post", "/api/scenarios/s1/injects")
    body = create["json"]
    assert body["inject_injector_contract"] == "c-fork"
    assert "inject_injector" not in body
    assert body["inject_title"] == "Wi-Fi harvest"
    assert body["inject_description"] == "Harvest saved Wi-Fi keys"
    assert body["inject_teams"] == ["t1"]
    assert body["inject_assets"] == ["a1"]
    assert body["inject_asset_groups"] == ["g1"]
    assert body["inject_tags"] == ["tag1"]
    assert body["inject_depends_duration"] == 120
    assert body["inject_depends_on"] == [{"dependency_relationship": {"inject_parent_id": "p1"}}]
    assert body["inject_content"] == {"obfuscator": "plain", "expectations": [{"expectation_type": "DETECTION"}]}

    [rewire] = api.of("put", "/injects/k1")
    assert rewire["json"]["inject_depends_on"] == [
        {
            "dependency_relationship": {"inject_parent_id": "i2"},
            "dependency_condition": {"mode": "and", "conditions": []},
        }
    ]
    assert api.of("put", "/injects/u1") == []

    [off] = api.of("put", "/injects/i1/activation")
    assert off["json"] == {"inject_enabled": False}
    assert api.of("delete") == []

    assert "Replaced inject i1 with i2" in content
    assert "Children rewired to the new inject: k1." in content
    assert "Old inject i1 disabled" in content


@pytest.mark.asyncio
async def test_replace_is_scenario_only(monkeypatch):
    from app.integrations.providers.openaev import injects

    api = _Api()
    monkeypatch.setattr(injects, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="c",
            name="manage_openaev_inject",
            arguments={
                "action": "replace",
                "scope": "simulation",
                "parent_id": "x1",
                "inject_id": "i1",
                "injector_contract_id": "c-fork",
            },
        )
    )
    assert "scope='scenario'" in result.content
    assert api.calls == []


@pytest.mark.asyncio
async def test_replace_onto_the_same_contract_writes_nothing(monkeypatch):
    api, content = await _run(monkeypatch, action="replace", inject_id="i1", injector_contract_id="c-old")

    assert "nothing to replace" in content
    assert api.of("post") == [] and api.of("put") == []


def test_the_description_names_the_rule_and_replace():
    executor = CallableToolExecutor()
    [tool] = [t for t in build_tools(TOKEN, executor) if t.name == "manage_openaev_inject"]

    assert "only to another version of the same payload" in tool.description
    assert "'replace'" in tool.description
    assert "replace" in tool.input_schema["properties"]["action"]["enum"]
