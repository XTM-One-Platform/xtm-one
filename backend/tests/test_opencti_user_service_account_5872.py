"""manage_opencti_user creates and converts OpenCTI service accounts (#5872).

OpenCTI 7.x: ``UserAddInput.user_service_account`` makes a service account with no
password and an optional email; the ``user_service_account`` fieldPatch key converts a
user to a service account (password cleared) and back (password generated).
"""

from typing import Any

import pytest

from app.integrations.providers.opencti import access, build_tools
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

TOKEN = "https://demo.opencti.io||test-token"


class _Recorder:
    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def __call__(self, client, base_url, headers, query, variables=None):
        self.calls.append((query, variables))
        return self.response, None


def _build(monkeypatch: pytest.MonkeyPatch, response: dict[str, Any]) -> tuple[CallableToolExecutor, _Recorder]:
    recorder = _Recorder(response)
    monkeypatch.setattr(access, "_graphql", recorder)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, live_writes=True)
    return executor, recorder


async def _run(executor: CallableToolExecutor, arguments: dict[str, Any]) -> ToolResult:
    return await executor.execute_tool(ToolCall(id="call-1", name="manage_opencti_user", arguments=arguments))


async def test_create_service_account_sends_the_flag_and_no_password(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(
        monkeypatch, {"userAdd": {"id": "u9", "name": "svc-test", "user_email": None, "user_service_account": True}}
    )
    result = await _run(executor, {"action": "create", "name": "svc-test", "user_service_account": True})
    assert not result.is_error, result.content
    assert "does not apply" not in result.content, result.content
    _, variables = rec.calls[-1]
    assert variables == {"input": {"name": "svc-test", "user_service_account": True}}
    assert "Created service account 'svc-test' (id: u9)." in result.content


async def test_create_service_account_with_a_password_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(monkeypatch, {})
    result = await _run(executor, {"action": "create", "name": "svc", "user_service_account": True, "password": "x"})
    assert "Nothing was written" in result.content
    assert rec.calls == []


async def test_create_regular_user_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(monkeypatch, {"userAdd": {"id": "u1", "name": "Alice", "user_email": "alice@example.com"}})
    result = await _run(
        executor, {"action": "create", "name": "Alice", "user_email": "alice@example.com", "password": "pw"}
    )
    assert not result.is_error, result.content
    _, variables = rec.calls[-1]
    assert variables == {"input": {"name": "Alice", "user_email": "alice@example.com", "password": "pw"}}
    assert "Created user 'Alice' <alice@example.com> (id: u1)." in result.content


@pytest.mark.parametrize("value", [True, False], ids=["convert-to-service-account", "convert-back-to-user"])
async def test_update_converts_in_both_directions(monkeypatch: pytest.MonkeyPatch, value: bool) -> None:
    executor, rec = _build(monkeypatch, {"userEdit": {"fieldPatch": {"id": "u1", "name": "Alice"}}})
    result = await _run(executor, {"action": "update", "user_id": "u1", "user_service_account": value})
    assert not result.is_error, result.content
    assert "does not apply" not in result.content, result.content
    _, variables = rec.calls[-1]
    assert variables == {"id": "u1", "input": [{"key": "user_service_account", "value": [value]}]}
    assert "Updated user u1 (user_service_account)." in result.content


async def test_update_without_the_flag_sends_no_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(monkeypatch, {"userEdit": {"fieldPatch": {"id": "u1", "name": "Bob"}}})
    result = await _run(executor, {"action": "update", "user_id": "u1", "name": "Bob"})
    assert not result.is_error, result.content
    _, variables = rec.calls[-1]
    assert variables == {"id": "u1", "input": [{"key": "name", "value": ["Bob"]}]}


async def test_flag_on_a_read_action_is_named_as_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, _ = _build(monkeypatch, {"users": {"edges": []}})
    result = await _run(executor, {"action": "list", "user_service_account": False})
    assert "does not apply user_service_account" in result.content, result.content


async def test_get_and_list_show_the_account_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    user = {"id": "u9", "name": "svc", "user_email": None, "account_status": "Active", "user_service_account": True}
    executor, _ = _build(monkeypatch, {"user": user, "users": {"edges": [{"node": user}]}})
    got = await _run(executor, {"action": "get", "user_id": "u9"})
    assert "kind: service account" in got.content, got.content
    listed = await _run(executor, {"action": "list"})
    assert "[service account]" in listed.content, listed.content
