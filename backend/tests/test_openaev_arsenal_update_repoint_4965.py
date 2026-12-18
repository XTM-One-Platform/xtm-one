"""A threat arsenal update saved as a new action lists and can repoint the injects (xtm-one #4965).

OpenAEV saves a content change of a payload as a new version with its own
injector contract; every inject keeps the old one. The update answer now leads
with the new id, lists the usages of the old action, and with
``repoint_injects`` moves the scenario injects and reads each one back.
"""

from __future__ import annotations

from typing import Any

from app.integrations.providers.openaev import build_tools, threat_arsenal
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"

CURRENT = {
    "injector_contract_id": "c1",
    "action_name": "Cleanup sweep",
    "action_platforms": ["Windows"],
    "action_expectations": ["DETECTION"],
    "action_domains": ["d1"],
    "action_type": "Command",
    "command_content": "whoami",
    "cleanup_command": "del old.txt",
    "action_execution_arch": "ALL_ARCHITECTURES",
}

USAGES = {
    "payload_usages": [
        {
            "usage_type": "inject",
            "usage_id": "i1",
            "usage_name": "Sweep A",
            "usage_scenario_id": "s1",
            "usage_scenario_name": "Scn",
        },
        {
            "usage_type": "inject",
            "usage_id": "i2",
            "usage_name": "Sweep B",
            "usage_scenario_id": "s1",
            "usage_scenario_name": "Scn",
        },
    ],
    "payload_usages_hidden_count": 0,
}


def _inject(inject_id: str, contract: str) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": f"Sweep {inject_id}",
        "inject_injector_contract": {"injector_contract_id": contract},
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": [],
        "inject_tags": [],
    }


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _Api:
    def __init__(
        self,
        new_id: str,
        usages: dict[str, Any] | None = None,
        refuse: set[str] | None = None,
        unreadable_after_put: set[str] | None = None,
    ) -> None:
        self.new_id = new_id
        self.usages = usages or USAGES
        self.refuse = refuse or set()
        self.unreadable_after_put = unreadable_after_put or set()
        self.put_done: set[str] = set()
        self.injects = {"i1": _inject("i1", "c1"), "i2": _inject("i2", "c1")}
        self.calls: list[tuple[str, str]] = []

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any
    ) -> tuple[Any, Any]:
        self.calls.append((method, path))
        if path == "/api/tags/upsert":
            return _Resp({"tag_id": "tag-ai"}), None
        if path.endswith("/usages"):
            return _Resp(self.usages), None
        if "/injects/" in path:
            iid = path.rsplit("/", 1)[1]
            if method == "put":
                if iid in self.refuse:
                    return None, "HTTP 400: not another version of the payload"
                self.injects[iid]["inject_injector_contract"] = {
                    "injector_contract_id": kw["json"]["inject_injector_contract"]
                }
                self.put_done.add(iid)
            elif iid in self.unreadable_after_put and iid in self.put_done:
                return None, "HTTP 503: unavailable"
            return _Resp(self.injects[iid]), None
        if method == "put":
            return _Resp({"injector_contract_id": self.new_id, "action_payload": {"payload_id": "p2"}}), None
        return _Resp({**CURRENT, "injector_contract_id": path.rsplit("/", 1)[1]}), None


async def _update(monkeypatch: Any, api: _Api, **extra: Any) -> str:
    monkeypatch.setattr(threat_arsenal, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="call-arsenal",
            name="manage_openaev_threat_arsenal",
            arguments={"action": "update", "action_id": "c1", "cleanup_command": "del new.txt", **extra},
        )
    )
    assert not result.is_error, result.content
    return result.content


async def test_a_new_action_leads_and_lists_the_injects_left_on_the_old_one(monkeypatch: Any) -> None:
    api = _Api("c2")
    content = await _update(monkeypatch, api)
    assert content.startswith("Updated as a NEW action c2; 2 usages still run the old action c1")
    assert "- scenario inject i1 'Sweep A', scenario Scn (s1)" in content
    assert "- scenario inject i2 'Sweep B', scenario Scn (s1)" in content
    assert not any(m == "put" and "/injects/" in p for m, p in api.calls)
    assert api.injects["i1"]["inject_injector_contract"]["injector_contract_id"] == "c1"


async def test_repoint_moves_both_injects_and_reads_them_back(monkeypatch: Any) -> None:
    api = _Api("c2")
    content = await _update(monkeypatch, api, repoint_injects=True)
    assert content.startswith("Updated as a NEW action c2; 2 of 2 usages moved off the old action c1, 0 still run it")
    assert "i1 'Sweep A', scenario Scn (s1): moved" in content
    assert "i2 'Sweep B', scenario Scn (s1): moved" in content
    assert ("put", "/api/scenarios/s1/injects/i1") in api.calls
    assert api.injects["i2"]["inject_injector_contract"]["injector_contract_id"] == "c2"


async def test_repoint_reports_a_refused_inject_and_never_moves_an_atomic_testing(monkeypatch: Any) -> None:
    usages = {
        "payload_usages": [
            *USAGES["payload_usages"],
            {"usage_type": "atomic_testing", "usage_id": "a1", "usage_name": "Lone test"},
        ],
        "payload_usages_hidden_count": 1,
    }
    api = _Api("c2", usages=usages, refuse={"i2"})
    content = await _update(monkeypatch, api, repoint_injects=True)
    assert "1 of 4 usages moved off the old action c1, 3 still run it" in content
    assert "i1 'Sweep A', scenario Scn (s1): moved" in content
    assert "i2 'Sweep B', scenario Scn (s1): refused (HTTP 400" in content
    assert "atomic testing a1 'Lone test': refused (only a scenario inject is moved" in content
    assert "1 more the credential cannot read (not moved)" in content


async def test_repoint_reports_a_failed_read_back_as_unverified_not_refused(monkeypatch: Any) -> None:
    api = _Api("c2", unreadable_after_put={"i2"})
    content = await _update(monkeypatch, api, repoint_injects=True)
    assert content.startswith(
        "Updated as a NEW action c2; 1 of 2 usages moved off the old action c1, "
        "1 unverified (move accepted, read back failed), 0 still run it"
    )
    assert "i1 'Sweep A', scenario Scn (s1): moved" in content
    assert "i2 'Sweep B', scenario Scn (s1): unverified (the move was accepted; read back failed: HTTP 503" in content
    assert "i2 'Sweep B', scenario Scn (s1): refused" not in content


async def test_an_update_that_keeps_the_action_id_reads_no_inject(monkeypatch: Any) -> None:
    api = _Api("c1")
    content = await _update(monkeypatch, api, repoint_injects=True)
    assert content.startswith("Updated threat arsenal action.\n")
    assert "NEW action" not in content
    assert not any(p.endswith("/usages") or "/injects/" in p for _, p in api.calls)
