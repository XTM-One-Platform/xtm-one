"""Renaming an existing Microsoft Teams chat (its topic) with update_microsoft_chat.

Synthetic tenant and IDs; Microsoft Graph is a fake recording every request.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.integrations.http import format_http_error
from app.integrations.providers import microsoft as ms
from app.integrations.providers.microsoft import (MicrosoftIntegration,
                                                  build_tools)
from app.integrations.providers.microsoft.teams_scope import (
    DROPPED_WHEN_SCOPED, ScopedChannel)
from app.services.integration_read_only import withhold_write_tools
from app.services.integration_tools import _SafeIntegrationExecutor
from app.services.tool_classification import infer_tool_type
from app.tools.base import CallableToolExecutor, ToolCall

GRAPH = "https://graph.microsoft.com/v1.0"
CHAT = "19:0f1e2d3c4b5a69788796a5b4c3d2e1f0@thread.v2"
ONE_ON_ONE = "19:a1b2c3d4-0000-4000-8000-000000000001_a1b2c3d4-0000-4000-8000-000000000002@unq.gbl.spaces"
TEAM = "5b3c2a1d-6e7f-4a8b-9c0d-1e2f3a4b5c6d"
CHANNEL = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.tacv2"
TOPIC = "\U0001f9ea Example Room"
FORBIDDEN = {"error": {"code": "Forbidden", "message": "Missing scope permissions on the request."}}


class _Response:
    def __init__(self, payload: Any) -> None:
        self._payload = payload
        self.status_code = 200

    def json(self) -> Any:
        return self._payload


class _Graph:
    """A fake Graph holding one chat; records every request."""

    def __init__(self, chat_type: str = "group", deny: str = "", ignore_patch: bool = False) -> None:
        self.chat_type = chat_type
        self.topic = "Old name"
        self.deny = deny
        self.ignore_patch = ignore_patch
        self.sent: list[tuple[str, str, dict | None]] = []

    async def __call__(self, _client, method, url, _provider, op, **kwargs):
        self.sent.append((method, url, kwargs.get("json")))
        if self.deny and self.deny == method:
            return None, format_http_error(httpx.Response(403, json=FORBIDDEN), "Microsoft", op)
        if url != f"{GRAPH}/chats/{CHAT}":
            raise AssertionError(f"unexpected {method} {url}")
        if method == "get":
            return _Response({"id": CHAT, "chatType": self.chat_type, "topic": self.topic}), None
        if method == "patch":
            if not self.ignore_patch:
                self.topic = kwargs["json"]["topic"]
            return _Response(None), None
        raise AssertionError(f"unexpected {method} {url}")


@pytest.fixture
def graph(monkeypatch):
    fake = _Graph()
    monkeypatch.setattr(ms._common, "safe_request", fake)
    return fake


async def _call(name: str, **arguments: Any):
    executor = CallableToolExecutor()
    build_tools(token="dummy", executor=executor)
    return await executor.execute_tool(ToolCall(id="call-1", name=name, arguments=arguments))


@pytest.mark.asyncio
async def test_a_group_chat_is_renamed_with_an_emoji_and_the_topic_is_read_back(graph):
    result = await _call("update_microsoft_chat", chat_id=CHAT, topic=TOPIC)

    assert ("patch", f"{GRAPH}/chats/{CHAT}", {"topic": TOPIC}) in graph.sent
    assert [method for method, _url, _body in graph.sent] == ["get", "patch", "get"]
    assert result.is_error is False
    assert result.content == f"Renamed chat {CHAT}: the topic is now {TOPIC!r} (was: Old name)."


@pytest.mark.asyncio
async def test_a_one_on_one_chat_id_is_refused_without_a_graph_call(graph):
    result = await _call("update_microsoft_chat", chat_id=ONE_ON_ONE, topic=TOPIC)

    assert result.is_error is True
    assert "one-on-one chat" in result.content
    assert graph.sent == []


@pytest.mark.asyncio
async def test_a_chat_graph_reports_as_one_on_one_is_never_patched(monkeypatch):
    fake = _Graph(chat_type="oneOnOne")
    monkeypatch.setattr(ms._common, "safe_request", fake)

    result = await _call("update_microsoft_chat", chat_id=CHAT, topic=TOPIC)

    assert result.is_error is True
    assert "one-on-one chat" in result.content
    assert all(method == "get" for method, _url, _body in fake.sent)


@pytest.mark.asyncio
async def test_a_refused_rename_names_the_permission(monkeypatch):
    fake = _Graph(deny="patch")
    monkeypatch.setattr(ms._common, "safe_request", fake)

    result = await _call("update_microsoft_chat", chat_id=CHAT, topic=TOPIC)

    assert result.is_error is True
    assert "access denied" in result.content
    assert "Chat.ReadWrite" in result.content


@pytest.mark.asyncio
async def test_a_read_back_that_differs_is_an_error(monkeypatch):
    fake = _Graph(ignore_patch=True)
    monkeypatch.setattr(ms._common, "safe_request", fake)

    result = await _call("update_microsoft_chat", chat_id=CHAT, topic=TOPIC)

    assert result.is_error is True
    assert "now reports the topic 'Old name'" in result.content


class _GraphFailingReadBack(_Graph):
    """Accepts the rename, then fails the read that follows it."""

    async def __call__(self, _client, method, url, _provider, op, **kwargs):
        if method == "get" and any(sent[0] == "patch" for sent in self.sent):
            self.sent.append((method, url, kwargs.get("json")))
            return None, format_http_error(httpx.Response(503, json={}), "Microsoft", op)
        return await super().__call__(_client, method, url, _provider, op, **kwargs)


@pytest.mark.asyncio
async def test_a_failed_read_back_is_an_error_saying_the_topic_is_unconfirmed(monkeypatch):
    fake = _GraphFailingReadBack()
    monkeypatch.setattr(ms._common, "safe_request", fake)

    result = await _call("update_microsoft_chat", chat_id=CHAT, topic=TOPIC)

    assert [method for method, _url, _body in fake.sent] == ["get", "patch", "get"]
    assert result.is_error is True
    assert "was accepted" in result.content
    assert "unconfirmed" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", ["", "   ", "x" * 251])
async def test_an_empty_or_too_long_topic_is_refused_without_a_graph_call(graph, topic):
    result = await _call("update_microsoft_chat", chat_id=CHAT, topic=topic)

    assert result.is_error is True
    assert graph.sent == []


def test_the_rename_is_a_write_withheld_on_a_read_only_binding():
    assert infer_tool_type("update_microsoft_chat") == "write"
    executor = CallableToolExecutor()
    defs = build_tools(token="dummy", executor=executor)
    assert "update_microsoft_chat" in {d.name for d in defs}
    kept = {d.name for d in withhold_write_tools(defs, executor, integration_label="Microsoft")}
    assert "update_microsoft_chat" not in kept


def test_a_teams_channel_scope_withdraws_the_rename():
    executor = _SafeIntegrationExecutor()
    scope = (ScopedChannel(team_id=TEAM, channel_id=CHANNEL),)
    names = {d.name for d in build_tools(token="dummy", executor=executor, teams_channel_scope=scope)}

    assert "update_microsoft_chat" in DROPPED_WHEN_SCOPED
    assert "update_microsoft_chat" not in names


def test_the_integration_requests_the_rename_permission():
    assert "Chat.ReadWrite" in MicrosoftIntegration().get_oauth_defaults().scopes
