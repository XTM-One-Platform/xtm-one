"""Threat arsenal create and update answer the expectations read back (xtm-one #3116).

The POST / PUT answer of /api/threat_arsenals may omit ``action_expectations``.
The tool used to format that answer and say "Measures: nothing" for an action
created with DETECTION. It now formats the GET read-back, falls back to the
expectations it sent when the read fails, and says "unknown" for a field that
is merely absent.
"""

from __future__ import annotations

from typing import Any

from app.integrations.providers.openaev import build_tools, threat_arsenal
from app.integrations.providers.openaev._common import _fmt_arsenal_action
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"

CREATE = {
    "action": "create",
    "action_type": "Command",
    "name": "Recon sweep",
    "platforms": ["Windows"],
    "expectations": ["DETECTION"],
    "expected_security_platforms": {"DETECTION": ["EDR"]},
    "domain_ids": ["d1"],
    "command_content": "whoami",
}

STORED = {
    "injector_contract_id": "a1",
    "action_name": "Recon sweep",
    "action_platforms": ["Windows"],
    "action_expectations": ["DETECTION"],
    "action_domains": ["d1"],
    "action_type": "Command",
    "command_content": "whoami",
    "action_execution_arch": "ALL_ARCHITECTURES",
}

NOTHING = "Measures: nothing"


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _Api:
    """Write answers omit the expectations; GET answers ``get_answer`` or fails."""

    def __init__(self, get_answer: Any = STORED, *, fail_read_back: bool = False) -> None:
        self.get_answer = get_answer
        self.fail_read_back = fail_read_back
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any
    ) -> tuple[Any, Any]:
        self.calls.append((method, path, action))
        if path == "/api/tags/upsert":
            return _Resp({"tag_id": "tag-ai"}), None
        if method in ("post", "put"):
            return _Resp({"injector_contract_id": "a1", "action_name": "Recon sweep"}), None
        if self.fail_read_back and action == "read back threat arsenal action":
            return None, "OpenAEV answered 500 on the read-back."
        return _Resp(self.get_answer), None


async def _run(monkeypatch: Any, api: _Api, arguments: dict[str, Any]) -> str:
    monkeypatch.setattr(threat_arsenal, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="call-arsenal", name="manage_openaev_threat_arsenal", arguments=arguments)
    )
    assert not result.is_error, result.content
    return result.content


async def test_create_answers_the_expectations_read_back(monkeypatch: Any) -> None:
    api = _Api()
    content = await _run(monkeypatch, api, CREATE)
    assert content.startswith("Created threat arsenal action.")
    assert "Measures: DETECTION" in content
    assert NOTHING not in content
    assert ("get", "/api/threat_arsenals/a1", "read back threat arsenal action") in api.calls


async def test_create_falls_back_to_the_expectations_sent(monkeypatch: Any) -> None:
    content = await _run(monkeypatch, _Api(fail_read_back=True), CREATE)
    assert "Measures: DETECTION" in content
    assert NOTHING not in content


async def test_update_answers_the_expectations_read_back(monkeypatch: Any) -> None:
    api = _Api()
    content = await _run(monkeypatch, api, {"action": "update", "action_id": "a1", "description": "New text"})
    assert content.startswith("Updated threat arsenal action.")
    assert "Measures: DETECTION" in content
    assert NOTHING not in content
    assert ("get", "/api/threat_arsenals/a1", "read back threat arsenal action") in api.calls


async def test_update_falls_back_to_the_expectations_sent(monkeypatch: Any) -> None:
    content = await _run(
        monkeypatch,
        _Api(fail_read_back=True),
        {"action": "update", "action_id": "a1", "description": "New text"},
    )
    assert "Measures: DETECTION" in content
    assert NOTHING not in content


async def test_an_action_read_back_with_no_expectations_still_measures_nothing(monkeypatch: Any) -> None:
    content = await _run(
        monkeypatch,
        _Api({**STORED, "action_expectations": []}),
        {"action": "update", "action_id": "a1", "expectations": []},
    )
    assert NOTHING in content


def test_an_empty_expectations_list_measures_nothing() -> None:
    assert NOTHING in _fmt_arsenal_action({"action_expectations": []}, detailed=True)


def test_an_absent_expectations_field_is_unknown_never_nothing() -> None:
    text = _fmt_arsenal_action({"injector_contract_id": "a1"}, detailed=True)
    assert NOTHING not in text
    assert "Measures: unknown" in text
