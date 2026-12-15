"""A threat arsenal update says when OpenAEV saved a new payload version (xtm-one #4878).

With the catalogue preview on, OpenAEV saves a content change of a local
payload as a new version with its own injector contract: the PUT answers a new
action id. The GET projection of the current action carries no
``action_payload``, so the version line used to stay empty. The update now
compares the action id the caller passed with the one answered.
"""

from __future__ import annotations

from typing import Any

from app.integrations.providers.openaev import build_tools, threat_arsenal
from app.integrations.providers.openaev.threat_arsenal import \
    _new_payload_version_line
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"

# GET projection: no action_payload (as OpenAEV answers it).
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


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _Api:
    def __init__(self, put_answer: dict[str, Any]) -> None:
        self.put_answer = put_answer

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any
    ) -> tuple[Any, Any]:
        if path == "/api/tags/upsert":
            return _Resp({"tag_id": "tag-ai"}), None
        if method == "put":
            return _Resp(self.put_answer), None
        if path.endswith("/" + str(self.put_answer.get("injector_contract_id"))):
            return _Resp({**CURRENT, **self.put_answer}), None
        return _Resp(CURRENT), None


async def _update(monkeypatch: Any, put_answer: dict[str, Any]) -> str:
    monkeypatch.setattr(threat_arsenal, "_api", _Api(put_answer))
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="call-arsenal",
            name="manage_openaev_threat_arsenal",
            arguments={"action": "update", "action_id": "c1", "cleanup_command": "del new.txt"},
        )
    )
    assert not result.is_error, result.content
    return result.content


async def test_an_update_saved_as_a_new_version_names_both_action_ids(monkeypatch: Any) -> None:
    content = await _update(
        monkeypatch,
        {"injector_contract_id": "c2", "action_payload": {"payload_id": "p2"}},
    )
    # xtm-one #4965: a new action id leads the answer.
    assert content.startswith("Updated as a NEW action c2")
    assert "\nSaved as a new payload version:" in content
    assert "the action id changed from c1 to c2" in content
    assert "previous_action_id: c1" in content
    assert "Use c2 from now on" in content
    assert "payload p2 runs on the new action c2" in content
    assert "still hold the previous content" in content


async def test_an_update_in_place_says_nothing_extra(monkeypatch: Any) -> None:
    content = await _update(
        monkeypatch,
        {"injector_contract_id": "c1", "action_payload": {"payload_id": "p1"}},
    )
    assert "Saved as a new payload version" not in content
    assert "previous_action_id" not in content


def test_the_line_falls_back_on_the_requested_action_id() -> None:
    after = {"injector_contract_id": "c2", "action_payload": {"payload_id": "p2"}}
    line = _new_payload_version_line({}, after, requested_id="c1")
    assert "the action id changed from c1 to c2" in line
    assert "action c1 and its payload are kept unchanged" in line
    assert _new_payload_version_line({}, after) == ""
    assert _new_payload_version_line({}, {"injector_contract_id": "c1"}, requested_id="c1") == ""
    no_payload = _new_payload_version_line({}, {"injector_contract_id": "c2"}, requested_id="c1")
    assert "Use c2 from now on: action c1" in no_payload
