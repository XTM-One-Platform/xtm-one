"""MCP servers an agent's owner allows on its public web widget (#3343).

Default deny stays: without ``web_mcp_server_ids`` (or the legacy
``allow_tools``) the widget connects no MCP server. A listed server is used
only while it is still one of the agent's servers and sends no credential.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1.public_chat import _run_public_agent_chat
from app.services.widget_mcp import (
    public_widget_eligible,
    validate_web_mcp_server_ids,
    widget_mcp_server_ids,
)
from app.tools import mcp_destinations
from tests.test_public_chat_hardening import _FakeDB, _make_public_agent, _patch_chat_pipeline

_PUBLIC_IP = "93.184.215.14"


@pytest.fixture(autouse=True)
def _dns(monkeypatch):
    """Every host resolves to a public address unless a test says otherwise."""
    answers = {}

    async def _resolve(host, port):
        return [(None, None, None, "", (answers.get(host, _PUBLIC_IP), port))]

    monkeypatch.setattr(mcp_destinations, "_resolve", _resolve)
    return answers


def _server(**overrides):
    fields = dict(
        id=uuid.uuid4(), enabled=True, name="docs", transport="streamable_http", command=None, args=[],
        env_enc=None, url="https://docs.example.com/mcp/", headers_enc=None, auth_mode="headers",
        access_token_enc=None, refresh_token_enc=None, relay_group_id=None, is_company_managed=False,
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


# --- Eligibility --------------------------------------------------------------


def test_a_remote_server_without_credentials_is_eligible():
    assert public_widget_eligible(_server())
    assert public_widget_eligible(_server(transport="sse"))


@pytest.mark.parametrize(
    "overrides",
    [
        {"headers_enc": "enc-headers"},
        {"auth_mode": "oauth"},
        {"transport": "stdio", "url": None, "command": "npx"},
        {"relay_group_id": uuid.uuid4()},
        {"url": "https://docs.example.com/mcp?api_key=sk-live-abcdef0123456789abcdef"},
        {"url": "https://user:hunter2@docs.example.com/mcp"},
        {"url": "http://localhost:8000/mcp"},
        {"url": "http://127.0.0.1:8000/mcp"},
        {"url": "http://10.0.0.12/mcp"},
        {"url": "http://intranet/mcp"},
    ],
    ids=["headers", "oauth", "stdio", "relay", "url-key", "url-password", "localhost", "loopback", "private", "short-name"],
)
def test_a_server_with_credentials_or_a_privileged_route_is_not_eligible(overrides):
    assert not public_widget_eligible(_server(**overrides))


def test_only_servers_still_bound_to_the_agent_are_listed():
    kept, dropped = str(uuid.uuid4()), str(uuid.uuid4())
    agent = _make_public_agent(mcp_server_ids=[kept], web_mcp_server_ids=[kept, dropped])
    assert widget_mcp_server_ids(agent) == [kept]
    assert widget_mcp_server_ids(_make_public_agent(mcp_server_ids=[kept])) == []


# --- Saving the list -------------------------------------------------------------


async def test_saving_keeps_eligible_bound_servers():
    srv = _server()
    db = _FakeDB({"MCPServer": [srv]})
    ids = await validate_web_mcp_server_ids(db, [str(srv.id), str(srv.id)], bound_ids=[str(srv.id)])
    assert ids == [str(srv.id)]


async def test_saving_refuses_a_server_the_agent_does_not_use():
    srv = _server()
    db = _FakeDB({"MCPServer": [srv]})
    with pytest.raises(HTTPException) as exc:
        await validate_web_mcp_server_ids(db, [str(srv.id)], bound_ids=[])
    assert exc.value.status_code == 400


async def test_saving_refuses_a_server_with_credentials():
    srv = _server(headers_enc="enc-headers")
    db = _FakeDB({"MCPServer": [srv]})
    with pytest.raises(HTTPException) as exc:
        await validate_web_mcp_server_ids(db, [str(srv.id)], bound_ids=[str(srv.id)])
    assert exc.value.status_code == 400
    assert "docs" in exc.value.detail


async def test_saving_refuses_a_host_resolving_to_a_private_address(_dns):
    srv = _server()
    _dns["docs.example.com"] = "10.0.0.12"
    with pytest.raises(HTTPException) as exc:
        await validate_web_mcp_server_ids(_FakeDB({"MCPServer": [srv]}), [str(srv.id)], bound_ids=[str(srv.id)])
    assert exc.value.status_code == 400


async def test_saving_drops_a_stored_server_that_no_longer_qualifies():
    stale, fresh = _server(headers_enc="enc-headers"), _server(name="other")
    db = _FakeDB({"MCPServer": [stale, fresh]})
    ids = await validate_web_mcp_server_ids(
        db, [str(stale.id), str(fresh.id)], bound_ids=[str(stale.id), str(fresh.id)], stored_ids=[str(stale.id)]
    )
    assert ids == [str(fresh.id)]


async def test_saving_refuses_a_malformed_id():
    with pytest.raises(HTTPException) as exc:
        await validate_web_mcp_server_ids(_FakeDB(), ["nope"], bound_ids=["nope"])
    assert exc.value.status_code == 400


# --- The widget turn ---------------------------------------------------------------


async def test_the_widget_connects_an_allowed_server_without_the_integrations(monkeypatch):
    recorder = _patch_chat_pipeline(monkeypatch, integration_tools=["github_create_issue"])
    srv = _server()
    agent = _make_public_agent(
        knowledge_base_ids=[],
        integration_bindings={"github": [str(uuid.uuid4())]},
        mcp_server_ids=[str(srv.id)],
        web_mcp_server_ids=[str(srv.id)],
        channel_config=None,
    )

    await _run_public_agent_chat(_FakeDB({"MCPServer": [srv]}), agent, [], "hello")

    assert "mcp_tool" in recorder["loop_tool_names"]
    assert recorder["integration_tools_called"] is False
    (runtime,) = recorder["mcp_runtimes"]
    assert runtime.server_id == str(srv.id)


async def test_the_widget_skips_an_allowed_server_that_gained_credentials(monkeypatch):
    recorder = _patch_chat_pipeline(monkeypatch)
    srv = _server(headers_enc="enc-headers")
    agent = _make_public_agent(
        knowledge_base_ids=[], mcp_server_ids=[str(srv.id)], web_mcp_server_ids=[str(srv.id)], channel_config=None
    )

    await _run_public_agent_chat(_FakeDB({"MCPServer": [srv]}), agent, [], "hello")

    assert recorder["mcp_runtimes"] == []
    assert "mcp_tool" not in (recorder["loop_tool_names"] or [])


async def test_the_widget_skips_an_allowed_server_now_resolving_privately(monkeypatch, _dns):
    recorder = _patch_chat_pipeline(monkeypatch)
    srv = _server()
    _dns["docs.example.com"] = "192.168.1.5"
    agent = _make_public_agent(
        knowledge_base_ids=[], mcp_server_ids=[str(srv.id)], web_mcp_server_ids=[str(srv.id)], channel_config=None
    )

    await _run_public_agent_chat(_FakeDB({"MCPServer": [srv]}), agent, [], "hello")

    assert recorder["mcp_runtimes"] == []


async def test_the_widget_connects_no_server_the_owner_did_not_allow(monkeypatch):
    recorder = _patch_chat_pipeline(monkeypatch)
    srv = _server()
    agent = _make_public_agent(knowledge_base_ids=[], mcp_server_ids=[str(srv.id)], channel_config=None)

    await _run_public_agent_chat(_FakeDB({"MCPServer": [srv]}), agent, [], "hello")

    assert recorder["mcp_managers"] == []


# --- The agent update route ------------------------------------------------------------


async def test_the_update_route_stores_the_validated_list(monkeypatch):
    from app.api.v1 import agents as agents_api
    from app.api.v1.schemas.agent import UpdateAgentRequest
    from tests.test_agent_update_partial_payload import _DummyAgent, _invoke_update

    srv_id = str(uuid.uuid4())
    seen = {}

    async def _validate(_db, requested, *, bound_ids, stored_ids=None):
        seen["args"] = (list(requested), list(bound_ids))
        return list(requested)

    monkeypatch.setattr(agents_api, "validate_web_mcp_server_ids", _validate)
    agent = _DummyAgent()
    agent.mcp_server_ids = [srv_id]

    updated, _ = await _invoke_update(monkeypatch, UpdateAgentRequest(web_mcp_server_ids=[srv_id]), agent=agent)

    assert seen["args"] == ([srv_id], [srv_id])
    assert updated.web_mcp_server_ids == [srv_id]


async def test_unbinding_a_server_drops_it_from_the_widget(monkeypatch):
    from app.api.v1.schemas.agent import UpdateAgentRequest
    from tests.test_agent_update_partial_payload import _DummyAgent, _invoke_update

    kept, dropped = str(uuid.uuid4()), str(uuid.uuid4())
    agent = _DummyAgent()
    agent.mcp_server_ids = [kept, dropped]
    agent.web_mcp_server_ids = [kept, dropped]

    updated, _ = await _invoke_update(monkeypatch, UpdateAgentRequest(mcp_server_ids=[kept]), agent=agent)

    assert updated.web_mcp_server_ids == [kept]
