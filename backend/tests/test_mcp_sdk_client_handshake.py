"""A standard MCP SDK client connects to XTM One's MCP servers again.

PR #5316 removed the ``initialize`` handshake and the 2025-03-26 to 2025-11-25
revisions, so every client opening with ``initialize`` (XTM One's own
``MCPConnection``, the ``mcp`` SDK, every hosted client of those revisions) got a
400 at connect. End to end over a real socket: the SDK's ``streamablehttp_client``
and ``ClientSession`` initialize, list the tools and call one against
``/mcp/xtm`` and ``/mcp/opencrq``.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from app.api.v1 import mcp_platform, mcp_xtm
from app.api.v1.mcp_transport import LEGACY_PROTOCOL_VERSIONS
from app.core.database import get_db
from app.services import ai_state
from app.tools.base import ToolDefinition

_TOOLS = [ToolDefinition(name="list_agents", description="List agents.", input_schema={"type": "object"})]


class _Executor:
    async def execute_tool(self, call):
        return SimpleNamespace(content=f"ran {call.name}", is_error=False)


class _Session:
    def __init__(self):
        self.info: dict = {}

    async def commit(self):
        pass


@pytest.fixture
def app(monkeypatch) -> FastAPI:
    async def _auth(_request, _db, _path):
        return SimpleNamespace(id=uuid.uuid4(), is_active=True, is_admin=True)

    async def _on(*_args, **_kwargs):
        return True

    async def _xtm_tools(_db, _user):
        return _TOOLS, _Executor()

    async def _platform_tools(_db, _provider, _registration, _user):
        return _TOOLS, _Executor()

    async def _registration(_db, _provider):
        return SimpleNamespace(integration_id=uuid.uuid4())

    async def _track(_registration):
        return None

    monkeypatch.setattr(mcp_xtm, "authenticate_user", _auth)
    monkeypatch.setattr(mcp_xtm, "xtm_mcp_enabled", _on)
    monkeypatch.setattr(mcp_xtm, "_build_xtm_tools", _xtm_tools)
    monkeypatch.setattr(mcp_platform, "authenticate_user", _auth)
    monkeypatch.setattr(mcp_platform, "_platform_mcp_enabled", _on)
    monkeypatch.setattr(mcp_platform, "_get_active_registration", _registration)
    monkeypatch.setattr(mcp_platform, "_build_platform_tools", _platform_tools)
    monkeypatch.setattr(mcp_platform, "_track_platform_tool_call", _track)
    monkeypatch.setattr(ai_state, "is_ai_enabled", _on)
    monkeypatch.setattr("app.api.v1.platform.is_agentic_ai_licensed", _on)

    application = FastAPI()
    application.include_router(mcp_platform.router, prefix="/mcp")
    application.include_router(mcp_xtm.router, prefix="/mcp")

    async def _db():
        yield _Session()

    application.dependency_overrides[get_db] = _db
    return application


@asynccontextmanager
async def _serve(application):
    server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=0, log_level="warning", lifespan="off"))
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/xtm", "/mcp/opencrq"])
async def test_a_standard_sdk_client_initializes_lists_and_calls(app, path):
    async with (
        asyncio.timeout(30),
        _serve(app) as base,
        streamablehttp_client(f"{base}{path}") as (read, write, _),
        ClientSession(read, write) as session,
    ):
        init = await session.initialize()
        tools = await session.list_tools()
        result = await session.call_tool("list_agents", {})

    assert init.protocolVersion in LEGACY_PROTOCOL_VERSIONS
    assert [tool.name for tool in tools.tools] == ["list_agents"]
    assert [getattr(block, "text", None) for block in result.content] == ["ran list_agents"]
