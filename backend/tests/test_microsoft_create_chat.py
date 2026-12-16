"""Tests for the create_microsoft_chat tool member serialization.

Microsoft Graph ``POST /chats`` requires every ``conversationMember`` to
carry at least one role (``owner`` or ``guest``); an empty ``roles`` list is
rejected with ``400 BadRequest`` ("Each chat member must have at least one
role"). These tests pin a fixed regression: one-on-one chat
members were serialized with ``roles: []``.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.microsoft import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

_GRAPH = "https://graph.microsoft.com/v1.0"


class _StubResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


def _make_fake_safe_request(chat_payload: dict[str, Any]):
    async def fake_safe_request(_client, method, url, _provider, _op, **kwargs):
        if method == "get" and url.endswith("/me"):
            return _StubResponse({"id": "me-123"}), None
        if method == "post" and url.endswith("/chats"):
            chat_payload.update(kwargs.get("json", {}))
            return _StubResponse({"id": "chat-123"}), None
        return _StubResponse({}), None

    return fake_safe_request


@pytest.mark.asyncio
async def test_create_microsoft_chat_sets_roles_for_one_on_one_members(monkeypatch):
    chat_payload: dict[str, Any] = {}

    from app.integrations.providers import microsoft as ms

    monkeypatch.setattr(ms._common, "safe_request", _make_fake_safe_request(chat_payload))

    executor = CallableToolExecutor()
    build_tools(token="dummy", executor=executor)

    result = await executor.execute_tool(
        ToolCall(
            id="call-1",
            name="create_microsoft_chat",
            arguments={"members": "alice@example.com"},
        )
    )

    assert not result.is_error, result.content
    assert chat_payload["chatType"] == "oneOnOne"
    members = chat_payload["members"]
    assert len(members) == 2
    # Every member (the authenticated user AND the invitee) must have a
    # non-empty role — Graph rejects empty ``roles`` with 400 BadRequest.
    assert all(m["roles"] == ["owner"] for m in members)
    # Member references must bind to the resolved /me id and the provided
    # email, in that order (authenticated user is added first).
    assert members[0]["user@odata.bind"] == f"{_GRAPH}/users('me-123')"
    assert members[1]["user@odata.bind"] == f"{_GRAPH}/users('alice@example.com')"


@pytest.mark.asyncio
async def test_create_microsoft_chat_sets_roles_and_topic_for_group_chat(monkeypatch):
    chat_payload: dict[str, Any] = {}

    from app.integrations.providers import microsoft as ms

    monkeypatch.setattr(ms._common, "safe_request", _make_fake_safe_request(chat_payload))

    executor = CallableToolExecutor()
    build_tools(token="dummy", executor=executor)

    result = await executor.execute_tool(
        ToolCall(
            id="call-2",
            name="create_microsoft_chat",
            arguments={
                "members": "alice@example.com, bob@example.com",
                "topic": "Deal Review",
            },
        )
    )

    assert not result.is_error, result.content
    assert chat_payload["chatType"] == "group"
    assert chat_payload["topic"] == "Deal Review"
    members = chat_payload["members"]
    assert len(members) == 3
    assert all(m["roles"] == ["owner"] for m in members)
    assert members[0]["user@odata.bind"] == f"{_GRAPH}/users('me-123')"
    assert members[1]["user@odata.bind"] == f"{_GRAPH}/users('alice@example.com')"
    assert members[2]["user@odata.bind"] == f"{_GRAPH}/users('bob@example.com')"


# -- reused 1:1 chats and the acting account (#5878) -------------------------

_ME = {"id": "me-123", "displayName": "CEO Office Assistant", "userPrincipalName": "office@example.com"}


class _StatusResponse(_StubResponse):
    def __init__(self, payload: dict[str, Any], status_code: int) -> None:
        super().__init__(payload)
        self.status_code = status_code


class _Graph:
    """A Graph stand-in answering ``/me``, ``POST /chats`` and message posts."""

    def __init__(self, chat: dict[str, Any], status_code: int = 201) -> None:
        self.chat = chat
        self.status_code = status_code
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(
        self, _client: Any, method: str, url: str, _provider: str, _op: str, **kwargs: Any
    ) -> tuple[_StubResponse, None]:
        self.calls.append((method, url, kwargs))
        if method == "get" and url.endswith("/me"):
            return _StubResponse(_ME), None
        if method == "post" and url.endswith("/chats"):
            return _StatusResponse(self.chat, self.status_code), None
        if method == "post" and url.endswith("/messages"):
            return _StubResponse({"id": "m-1", "createdDateTime": "2026-12-16T10:00:00Z"}), None
        return _StubResponse({}), None

    def me_reads(self) -> int:
        return sum(1 for method, url, _ in self.calls if method == "get" and url.endswith("/me"))


async def _run(monkeypatch: pytest.MonkeyPatch, graph: _Graph, *calls: tuple[str, dict[str, Any]]) -> list[str]:
    from app.integrations.providers import microsoft as ms

    monkeypatch.setattr(ms._common, "safe_request", graph)
    executor = CallableToolExecutor()
    build_tools(token="dummy", executor=executor)
    out: list[str] = []
    for index, (name, arguments) in enumerate(calls):
        result = await executor.execute_tool(ToolCall(id=f"c{index}", name=name, arguments=arguments))
        assert not result.is_error, result.content
        out.append(result.content)
    return out


@pytest.mark.asyncio
async def test_an_existing_one_on_one_chat_is_reported_as_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"id": "19:old@unq.gbl.spaces", "createdDateTime": "2026-10-01T08:00:00Z"}, status_code=200)

    (content,) = await _run(
        monkeypatch, graph, ("create_microsoft_chat", {"members": "alice@example.com", "message": "hello"})
    )

    assert content.startswith("Existing 1:1 chat reused (created 2026-10-01T08:00:00Z)"), content
    assert "Chat created" not in content
    assert "Chat ID: 19:old@unq.gbl.spaces" in content
    assert "Initial message sent." in content
    assert content.endswith(" Sent as: CEO Office Assistant (office@example.com).")


@pytest.mark.asyncio
async def test_a_new_one_on_one_chat_is_reported_as_created(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    graph = _Graph({"id": "19:new@unq.gbl.spaces", "createdDateTime": now})

    (content,) = await _run(monkeypatch, graph, ("create_microsoft_chat", {"members": "alice@example.com"}))

    assert content.startswith("Chat created. Chat ID: 19:new@unq.gbl.spaces. Type: oneOnOne."), content
    assert "reused" not in content
    assert content.endswith(" Sent as: CEO Office Assistant (office@example.com).")


@pytest.mark.asyncio
async def test_a_200_without_a_creation_date_still_reads_as_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"id": "19:old@unq.gbl.spaces"}, status_code=200)

    (content,) = await _run(monkeypatch, graph, ("create_microsoft_chat", {"members": "alice@example.com"}))

    assert content.startswith("Existing 1:1 chat reused (created at an unknown date)"), content


@pytest.mark.asyncio
async def test_a_group_chat_keeps_the_created_wording_with_the_acting_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph({"id": "19:grp@thread.v2", "createdDateTime": "2026-10-01T08:00:00Z"}, status_code=200)

    (content,) = await _run(
        monkeypatch, graph, ("create_microsoft_chat", {"members": "alice@example.com, bob@example.com"})
    )

    assert content.startswith("Chat created. Chat ID: 19:grp@thread.v2. Type: group."), content
    assert content.endswith(" Sent as: CEO Office Assistant (office@example.com).")


@pytest.mark.asyncio
async def test_a_chat_send_names_the_acting_account_and_reads_me_once_per_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph({"id": "19:new@unq.gbl.spaces"})
    chat = "19:1f2e3d4c5b6a79880716253443526170@thread.v2"

    first, second = await _run(
        monkeypatch,
        graph,
        ("send_microsoft_chat_message", {"chat_id": chat, "message": "one"}),
        ("create_microsoft_chat", {"members": "alice@example.com"}),
    )

    assert first.startswith("Chat message sent. Message ID: m-1."), first
    assert first.endswith(" Sent as: CEO Office Assistant (office@example.com).")
    assert second.endswith(" Sent as: CEO Office Assistant (office@example.com).")
    assert graph.me_reads() == 1
