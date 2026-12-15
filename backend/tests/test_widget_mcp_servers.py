"""The MCP servers a visitor of an agent's public chat widget may call (#3343).

Default deny holds: without ``web_embed.allow_tools`` the widget calls no MCP
server but the ones its owner allowed one by one (``Agent.web_mcp_server_ids``),
and only a server that holds no credential qualifies - on save, and again on
every widget turn.
"""

from __future__ import annotations

import json
import socket
import uuid
from types import SimpleNamespace

import pytest
from app.api.v1.public_chat import _run_public_agent_chat
from app.core.security import encrypt_value
from app.services.builtin_tools.loaders import scoped_mcp_tools
from app.services.widget_mcp_servers import (allowed_widget_server_ids,
                                             checked_widget_server_ids,
                                             widget_blocker,
                                             widget_server_ids_to_load)
from app.tools import mcp_destinations
from app.tools.mcp_client import MCPServerRuntime, mcp_http_client_factory
from fastapi import HTTPException
from tests.test_public_chat_hardening import (_FakeDB, _make_public_agent,
                                              _make_tool, _patch_chat_pipeline)

DOCS_URL = "https://filigran.io/docs/mcp/"

#: What the stand-in resolver answers: name -> addresses.
_DNS = {"filigran.io": ["93.184.216.34"], "mcp.internal.example": ["10.0.0.5"]}


@pytest.fixture(autouse=True)
def _dns(monkeypatch):
    async def _resolve(host: str, port: int) -> list:
        if host not in _DNS:
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in _DNS[host]]

    monkeypatch.setattr(mcp_destinations, "_resolve", _resolve)


def _server(**overrides) -> SimpleNamespace:
    fields = dict(
        id=uuid.uuid4(),
        name="XTM docs",
        enabled=True,
        transport="streamable_http",
        command=None,
        args=[],
        env_enc=None,
        url=DOCS_URL,
        headers_enc=None,
        auth_mode="headers",
        access_token_enc=None,
        token_expires_at=None,
        relay_group_id=None,
        is_company_managed=False,
        credential_mode="shared",
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


# ---------------------------------------------------------------------------
# Which servers qualify
# ---------------------------------------------------------------------------


def test_a_public_unauthenticated_remote_server_qualifies():
    assert widget_blocker(_server()) is None
    assert widget_blocker(_server(transport="sse")) is None
    # Headers saved empty are no headers.
    assert widget_blocker(_server(headers_enc=encrypt_value(json.dumps({})))) is None


@pytest.mark.parametrize(
    ("overrides", "blocker"),
    [
        ({"transport": "stdio", "url": None, "command": "npx"}, "transport"),
        ({"auth_mode": "oauth"}, "oauth"),
        ({"headers_enc": encrypt_value(json.dumps({"Authorization": "Bearer sk-live"}))}, "headers"),
        ({"headers_enc": encrypt_value(json.dumps({"X-Tenant": "acme"}))}, "headers"),
        # Unreadable: it may hold anything.
        ({"headers_enc": "not-a-fernet-token"}, "headers"),
        ({"relay_group_id": uuid.uuid4()}, "relay"),
        ({"url": "https://mcp.example.com/mcp?api_key=sk-1234567890abcdef"}, "url_credential"),
        ({"url": "https://user:secret@mcp.example.com/mcp"}, "url_credential"),
        ({"url": "http://10.0.0.5/mcp"}, "address"),
        ({"url": "http://127.0.0.1:8000/mcp"}, "address"),
        ({"url": "http://localhost:8000/mcp"}, "address"),
        ({"url": "http://intranet-mcp/mcp"}, "address"),
    ],
)
def test_a_server_holding_a_credential_or_a_network_position_does_not(overrides, blocker):
    assert widget_blocker(_server(**overrides)) == blocker


def test_the_allowed_list_keeps_only_servers_the_agent_still_uses():
    kept, dropped = str(uuid.uuid4()), str(uuid.uuid4())
    agent = SimpleNamespace(mcp_server_ids=[kept], web_mcp_server_ids=[dropped, kept.upper(), "junk", kept])
    assert allowed_widget_server_ids(agent) == [kept]
    assert allowed_widget_server_ids(SimpleNamespace(mcp_server_ids=[kept], web_mcp_server_ids=None)) == []


def test_the_agent_tool_scope_applies_per_server():
    tools = [_make_tool("search_docs"), _make_tool("read_page")]
    sid = str(uuid.uuid4())
    assert [t.name for t in scoped_mcp_tools(tools, {sid: ["search_docs"]}, sid)] == ["search_docs"]
    assert scoped_mcp_tools(tools, {sid: None}, sid) == tools
    assert scoped_mcp_tools(tools, None, sid) == tools


# ---------------------------------------------------------------------------
# Saving the list
# ---------------------------------------------------------------------------


async def test_saving_an_unauthenticated_server_of_the_agent():
    srv = _server()
    db = _FakeDB({"MCPServer": [srv]})
    stored = await checked_widget_server_ids(db, [str(srv.id), str(srv.id)], agent_mcp_server_ids=[str(srv.id)])
    assert stored == [str(srv.id)]
    assert await checked_widget_server_ids(db, [], agent_mcp_server_ids=[str(srv.id)]) == []


async def test_saving_a_server_the_agent_does_not_use_is_refused():
    srv = _server()
    with pytest.raises(HTTPException) as refused:
        await checked_widget_server_ids(_FakeDB({"MCPServer": [srv]}), [str(srv.id)], agent_mcp_server_ids=[])
    assert refused.value.status_code == 400
    assert "not one of the agent's MCP servers" in refused.value.detail


async def test_saving_a_server_with_a_credential_is_refused():
    srv = _server(auth_mode="oauth", name="GitHub")
    with pytest.raises(HTTPException) as refused:
        await checked_widget_server_ids(
            _FakeDB({"MCPServer": [srv]}), [str(srv.id)], agent_mcp_server_ids=[str(srv.id)]
        )
    assert refused.value.status_code == 400
    assert "'GitHub'" in refused.value.detail and "(oauth)" in refused.value.detail


@pytest.mark.parametrize("url", ["https://mcp.internal.example/mcp", "https://unknown.example/mcp"])
async def test_saving_a_server_whose_name_is_not_public_now_is_refused(url):
    srv = _server(url=url, name="Internal")
    with pytest.raises(HTTPException) as refused:
        await checked_widget_server_ids(
            _FakeDB({"MCPServer": [srv]}), [str(srv.id)], agent_mcp_server_ids=[str(srv.id)]
        )
    assert refused.value.status_code == 400
    assert "'Internal'" in refused.value.detail and "(address)" in refused.value.detail


async def test_saving_something_that_is_not_a_server_id_is_refused():
    with pytest.raises(HTTPException) as refused:
        await checked_widget_server_ids(_FakeDB(), ["not-an-id"], agent_mcp_server_ids=[])
    assert refused.value.status_code == 400


# ---------------------------------------------------------------------------
# The widget turn
# ---------------------------------------------------------------------------


async def test_a_turn_loads_only_the_allowed_servers_that_still_qualify():
    public, gained_a_token = _server(), _server(auth_mode="oauth")
    agent = SimpleNamespace(
        mcp_server_ids=[str(public.id), str(gained_a_token.id)],
        web_mcp_server_ids=[str(public.id), str(gained_a_token.id)],
    )
    db = _FakeDB({"MCPServer": [public, gained_a_token]})
    assert await widget_server_ids_to_load(db, agent) == [str(public.id)]


async def test_the_widget_calls_an_allowed_server_without_the_tools_opt_in(monkeypatch):
    recorder = _patch_chat_pipeline(monkeypatch)
    srv = _server()
    agent = _make_public_agent(
        knowledge_base_ids=[],
        mcp_server_ids=[str(srv.id)],
        web_mcp_server_ids=[str(srv.id)],
        channel_config=None,
    )

    await _run_public_agent_chat(_FakeDB({"MCPServer": [srv]}), agent, [], "how do I install?")

    (runtime,) = recorder["mcp_runtimes"]
    assert runtime.url == DOCS_URL and runtime.server_id == str(srv.id)
    assert "mcp_tool" in recorder["loop_tool_names"]
    # Reached for a visitor with no account: public addresses only, and its
    # failures counted apart from the agent's other conversations.
    assert runtime.public_only is True
    assert runtime.failure_key == f"{srv.id}:user:public-widget"


async def test_a_public_only_connection_is_never_routed_and_reaches_public_addresses_only():
    import httpx
    from app.core import security_options
    from app.core.egress import EgressRoute

    with pytest.raises(ValueError, match="never routed"):
        mcp_http_client_factory(EgressRoute(group_id="g", source_type="mcp_server", source_id="s"), public_only=True)
    # The most permissive platform policy: the connection is still held to public addresses.
    security_options.publish_stored({"mcp_server_url_policy": "permissive", "mcp_server_trusted_origins": []})
    async with mcp_http_client_factory(None, public_only=True)() as client:
        with pytest.raises(httpx.ConnectError, match="This MCP server URL is not allowed"):
            await client.get("http://mcp.internal.example/mcp")
    assert MCPServerRuntime(name="x", transport="streamable_http").public_only is False


async def test_the_widget_keeps_the_agent_tool_scope_on_an_allowed_server(monkeypatch):
    recorder = _patch_chat_pipeline(monkeypatch)
    srv = _server()
    agent = _make_public_agent(
        knowledge_base_ids=[],
        mcp_server_ids=[str(srv.id)],
        web_mcp_server_ids=[str(srv.id)],
        mcp_allowed_tools={str(srv.id): ["search_docs"]},
        channel_config=None,
    )

    await _run_public_agent_chat(_FakeDB({"MCPServer": [srv]}), agent, [], "how do I install?")

    assert recorder["mcp_runtimes"]
    assert "mcp_tool" not in (recorder["loop_tool_names"] or [])


async def test_the_widget_skips_an_allowed_server_that_gained_a_credential(monkeypatch):
    recorder = _patch_chat_pipeline(monkeypatch)
    srv = _server(auth_mode="oauth", access_token_enc="enc-token")
    agent = _make_public_agent(
        knowledge_base_ids=[],
        mcp_server_ids=[str(srv.id)],
        web_mcp_server_ids=[str(srv.id)],
        channel_config=None,
    )

    await _run_public_agent_chat(_FakeDB({"MCPServer": [srv]}), agent, [], "hello")

    assert recorder["mcp_runtimes"] == []
    assert recorder["mcp_managers"] == []


async def test_the_widget_calls_no_server_its_owner_did_not_allow(monkeypatch):
    recorder = _patch_chat_pipeline(monkeypatch)
    srv = _server()
    agent = _make_public_agent(
        knowledge_base_ids=[], mcp_server_ids=[str(srv.id)], web_mcp_server_ids=[], channel_config=None
    )

    await _run_public_agent_chat(_FakeDB({"MCPServer": [srv]}), agent, [], "hello")

    assert recorder["mcp_managers"] == []


# ---------------------------------------------------------------------------
# The Security Audit
# ---------------------------------------------------------------------------


class _AuditDB:
    def __init__(self, rows: list[SimpleNamespace]):
        self._rows = rows

    async def execute(self, _stmt):
        return SimpleNamespace(all=lambda: self._rows)


async def test_the_audit_names_the_widgets_that_call_mcp_servers():
    from app.api.v1 import security_audit

    used, unbound = str(uuid.uuid4()), str(uuid.uuid4())
    rows = [
        SimpleNamespace(name="Docs assistant", mcp_server_ids=[used], web_mcp_server_ids=[used]),
        # Allowed, then taken off the agent: the widget no longer calls it.
        SimpleNamespace(name="Support", mcp_server_ids=[], web_mcp_server_ids=[unbound]),
    ]
    findings: list = []
    await security_audit._check_public_widget_mcp_servers(_AuditDB(rows), findings)

    (finding,) = findings
    assert (finding.id, finding.category, finding.severity) == ("web.public_widget_mcp_servers_on", "web", "info")
    assert finding.title.startswith("1 public chat widget(s)")
    assert "Docs assistant" in finding.description and "Support" not in finding.description

    findings = []
    await security_audit._check_public_widget_mcp_servers(_AuditDB([]), findings)
    assert findings == []
