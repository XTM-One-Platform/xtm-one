"""Threat arsenal status is never silently dropped (xtm-one #5727).

OpenAEV stores an action's status only at creation: no update input carries
it. ``update`` with status alone used to answer "Updated threat arsenal
action." with nothing applied, and ``list`` with status returned the unfiltered
list. Now update names status as not applied (or refuses when it is the only
change) and points to revoke, every requested field the read-back does not hold
is named, and list filters on the status (#6468).
"""

from __future__ import annotations

import json
from typing import Any

from app.integrations.providers.openaev import build_tools, threat_arsenal
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"

STORED = {
    "injector_contract_id": "a1",
    "action_name": "Recon sweep",
    "action_description": "Old text",
    "action_platforms": ["Windows"],
    "action_expectations": ["DETECTION"],
    "action_domains": ["d1"],
    "action_type": "Command",
    "command_content": "whoami",
    "action_execution_arch": "ALL_ARCHITECTURES",
    "action_status": "VERIFIED",
}


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _Api:
    """GET answers ``stored``; a PUT is recorded and applied when ``applies``."""

    def __init__(self, *, applies: bool = True) -> None:
        self.stored = dict(STORED)
        self.applies = applies
        self.calls: list[tuple[str, str, Any]] = []

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any
    ) -> tuple[Any, Any]:
        self.calls.append((method, path, kw.get("json")))
        if method == "put":
            if self.applies:
                body = kw.get("json") or {}
                self.stored.update({k: v for k, v in body.items() if k != "action_status"})
            return _Resp({"injector_contract_id": "a1"}), None
        if method == "post":
            return _Resp({"content": [STORED], "totalElements": 1}), None
        return _Resp(dict(self.stored)), None


async def _run(monkeypatch: Any, api: _Api, arguments: dict[str, Any]) -> str:
    monkeypatch.setattr(threat_arsenal, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="call-arsenal", name="manage_openaev_threat_arsenal", arguments=arguments)
    )
    return result.content


def _writes(api: _Api) -> list[tuple[str, str, Any]]:
    return [c for c in api.calls if c[0] in ("put", "post", "delete")]


async def test_update_with_status_only_is_refused_and_writes_nothing(monkeypatch: Any) -> None:
    api = _Api()
    content = await _run(monkeypatch, api, {"action": "update", "action_id": "a1", "status": "DEPRECATED"})
    assert "Updated threat arsenal action." not in content
    assert content.startswith("Refused: nothing was written.")
    assert "only at creation" in content
    assert "action='revoke'" in content
    assert "OpenAEV UI" not in content
    assert _writes(api) == []


async def test_update_with_status_in_config_only_is_refused(monkeypatch: Any) -> None:
    api = _Api()
    content = await _run(
        monkeypatch,
        api,
        {"action": "update", "action_id": "a1", "config": '{"action_status": "DEPRECATED"}'},
    )
    assert content.startswith("Refused: nothing was written.")
    assert _writes(api) == []


async def test_update_with_status_and_description_applies_the_description_and_names_status(
    monkeypatch: Any,
) -> None:
    api = _Api()
    content = await _run(
        monkeypatch,
        api,
        {"action": "update", "action_id": "a1", "status": "DEPRECATED", "description": "New text"},
    )
    assert content.startswith("Updated threat arsenal action in part. Not applied by OpenAEV:")
    assert "status: OpenAEV sets an action's status only at creation" in content
    puts = [c for c in api.calls if c[0] == "put"]
    assert len(puts) == 1
    assert puts[0][2]["action_description"] == "New text"
    assert "action_status" not in puts[0][2]


async def test_update_names_a_field_openaev_did_not_apply(monkeypatch: Any) -> None:
    content = await _run(
        monkeypatch,
        _Api(applies=False),
        {"action": "update", "action_id": "a1", "description": "New text"},
    )
    assert "Updated threat arsenal action." not in content
    assert "Not applied by OpenAEV:" in content
    assert "action_description: sent 'New text', OpenAEV holds 'Old text'" in content


async def test_an_applied_update_still_answers_updated(monkeypatch: Any) -> None:
    content = await _run(monkeypatch, _Api(), {"action": "update", "action_id": "a1", "description": "New text"})
    assert content.startswith("Updated threat arsenal action.\n")
    assert "Not applied" not in content


async def test_list_with_status_filters_never_an_unfiltered_list(monkeypatch: Any) -> None:
    for action in ("list", "list_non_tabletop"):
        api = _Api()
        content = await _run(monkeypatch, api, {"action": action, "status": "unverified"})
        assert content.startswith("Threat arsenal actions (1 of 1)")
        assert [c[2]["filterGroup"] for c in api.calls] == [
            {"mode": "and", "filters": [{"key": "action_payload_status", "operator": "eq", "values": ["UNVERIFIED"]}]}
        ]


async def test_list_status_composes_with_a_filter_and_refuses_what_it_cannot(monkeypatch: Any) -> None:
    clause = {"key": "action_platforms", "operator": "eq", "values": ["Linux"]}
    api = _Api()
    arguments = {"action": "list", "status": "VERIFIED"}
    await _run(monkeypatch, api, {**arguments, "filter_group": json.dumps({"mode": "and", "filters": [clause]})})
    assert [f["key"] for f in api.calls[0][2]["filterGroup"]["filters"]] == [
        "action_platforms",
        "action_payload_status",
    ]

    api = _Api()
    content = await _run(
        monkeypatch, api, {**arguments, "filter_group": json.dumps({"mode": "or", "filters": [clause]})}
    )
    assert "broaden the results" in content
    content = await _run(monkeypatch, api, {"action": "list", "config": '{"action_status": "RETIRED"}'})
    assert content.startswith("status must be one of")
    assert api.calls == []


async def test_create_still_sets_the_status(monkeypatch: Any) -> None:
    api = _Api()
    await _run(
        monkeypatch,
        api,
        {
            "action": "create",
            "action_type": "Command",
            "name": "Recon sweep",
            "platforms": ["Windows"],
            "expectations": ["DETECTION"],
            "domain_ids": ["d1"],
            "command_content": "whoami",
            "status": "UNVERIFIED",
        },
    )
    creates = [c for c in api.calls if c[0] == "post" and c[1] == "/api/threat_arsenals"]
    assert creates and creates[0][2]["action_status"] == "UNVERIFIED"
