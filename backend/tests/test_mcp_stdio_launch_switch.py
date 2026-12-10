"""``DISABLE_STDIO_MCP_SERVERS``: no stdio MCP server process starts when it is set.

The switch is read where the process is spawned (``MCPConnection.connect``),
so it holds for every path that runs a server - test, refresh, chat,
assignments, the saved servers included - and for any path added later: the
tripwire below fails when stdio is reached anywhere else.
"""

from __future__ import annotations

import ast
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import app.tools.mcp_client as mcp_client
from app.core.config import Settings, settings
from app.core.security_options import SECURITY_OPTIONS
from app.tools.base import ToolCall, ToolDefinition
from app.tools.mcp_client import (
    STDIO_DISABLED,
    MCPConnection,
    MCPManager,
    MCPServerRuntime,
    MCPStdioDisabledError,
)
from tests.app_sources import modules, relative, walk

_STDIO = MCPServerRuntime(name="Local tools", transport="stdio", command="node", args=["server.js"], server_id="s-1")


class _SpawnedError(Exception):
    """Raised by the fake transport: the process would have started."""


def _record_spawns(monkeypatch) -> list[object]:
    spawned: list[object] = []

    def _stdio_client(*args, **kwargs):
        spawned.append(kwargs.get("server"))
        raise _SpawnedError

    monkeypatch.setattr(mcp_client, "stdio_client", _stdio_client)
    monkeypatch.setattr(mcp_client, "_resolve_stdio_command", lambda command, args: (command, list(args)))
    return spawned


async def _no_circuit(_key):
    raise AssertionError("a refused start must not reach the circuit breaker")


@pytest.mark.parametrize("force", [False, True])
async def test_the_switch_refuses_the_start_before_anything_runs(monkeypatch, force):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    spawned = _record_spawns(monkeypatch)
    monkeypatch.setattr(mcp_client, "_is_mcp_circuit_open", _no_circuit)
    started: list[str] = []
    monkeypatch.setattr(mcp_client._StderrCapture, "start", lambda self: started.append("stderr"))

    with pytest.raises(MCPStdioDisabledError, match="stdio MCP servers are disabled"):
        await MCPConnection(_STDIO).connect(force=force)

    assert spawned == []
    assert started == []


async def test_the_switch_off_lets_a_stdio_server_start(monkeypatch):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", False)
    spawned = _record_spawns(monkeypatch)

    with pytest.raises(_SpawnedError):
        await MCPConnection(_STDIO).connect(force=True)

    assert len(spawned) == 1


async def test_a_refused_start_is_logged_at_warning(monkeypatch, caplog):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    _record_spawns(monkeypatch)

    with caplog.at_level("WARNING", logger="app.tools.mcp_client"), pytest.raises(MCPStdioDisabledError):
        await MCPConnection(_STDIO).connect(force=True)

    refused = [
        r for r in caplog.records if r.levelname == "WARNING" and "Refused to start stdio MCP server" in r.getMessage()
    ]
    assert len(refused) == 1
    assert "'Local tools'" in refused[0].getMessage()
    assert "s-1" in refused[0].getMessage()


async def test_a_connection_test_reports_the_refusal(monkeypatch):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    spawned = _record_spawns(monkeypatch)

    result = await MCPManager().test_connection(_STDIO)

    assert result["status"] == "error"
    assert result["message"].startswith("Cannot start MCP server: stdio MCP servers are disabled")
    assert spawned == []


async def test_a_saved_server_used_by_an_agent_returns_an_error_result(monkeypatch):
    # The cached-tools path: the run offers the server's saved tools and
    # connects on the first call. The call fails as a tool result, the run goes on.
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    spawned = _record_spawns(monkeypatch)
    cached = [ToolDefinition(name="list_files", description="List files", input_schema={"type": "object"})]
    conn = MCPConnection(_STDIO, cached_tools=cached)

    result = await conn.execute_tool(ToolCall(id="c-1", name="list_files", arguments={}))

    assert result.is_error
    assert "stdio MCP servers are disabled" in result.content
    assert conn.unreachable
    assert spawned == []


async def test_a_connection_test_result_carries_the_refusal_code(monkeypatch):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    _record_spawns(monkeypatch)

    result = await MCPManager().test_connection(_STDIO)

    assert result["error_code"] == STDIO_DISABLED


async def test_connect_server_raises_the_refusal(monkeypatch):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    spawned = _record_spawns(monkeypatch)

    with pytest.raises(MCPStdioDisabledError):
        await MCPManager().connect_server(_STDIO)
    assert spawned == []


# --- the callers -----------------------------------------------------------


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> Any:
        return SimpleNamespace(all=lambda: self._rows)


class _DB:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    async def execute(self, _query: Any) -> _Rows:
        return _Rows(self._rows)

    async def commit(self) -> None:
        return None

    async def refresh(self, _row: Any) -> None:
        return None

    def in_transaction(self) -> bool:
        return False


class _Composite:
    def __init__(self) -> None:
        self.added: list[str] = []

    def add_tools(self, tools: list[Any], _executor: Any) -> None:
        self.added.extend(t.name for t in tools)


def _server(transport: str, **extra: Any) -> SimpleNamespace:
    fields = {
        "id": uuid.uuid4(),
        "name": f"{transport} server",
        "transport": transport,
        "enabled": True,
        "discovered_tools": [{"name": f"{transport}_tool", "description": "", "input_schema": {"type": "object"}}],
        "oauth_metadata_url": None,
        "auth_mode": "headers",
    }
    fields.update(extra)
    return SimpleNamespace(**fields)


def _runtime_of(srv: Any) -> MCPServerRuntime:
    if srv.transport == "stdio":
        return MCPServerRuntime(name=srv.name, transport="stdio", command="node", server_id=str(srv.id))
    return MCPServerRuntime(
        name=srv.name, transport=srv.transport, url="https://mcp.example.com/mcp", server_id=str(srv.id)
    )


async def _build_runtime(srv: Any, _credential: Any = None) -> MCPServerRuntime:
    return _runtime_of(srv)


async def test_an_agent_run_leaves_a_stdio_server_out_and_says_it_is_disabled(monkeypatch):
    from app.services.builtin_tools import load_mcp_tools
    from app.services.builtin_tools.loaders import format_mcp_unavailable_prompt

    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    spawned = _record_spawns(monkeypatch)
    monkeypatch.setattr("app.api.v1.helpers.build_mcp_runtime", _build_runtime)
    stdio, http = _server("stdio"), _server("streamable_http")
    composite = _Composite()

    manager = await load_mcp_tools(_DB([stdio, http]), [stdio.id, http.id], composite)

    # The stdio server's saved tools are not offered; the HTTP server's are.
    assert composite.added[:1] == ["streamable_http_tool"]
    assert "stdio_tool" not in composite.added
    assert manager.failed_servers == ["stdio server"]
    assert manager.disabled_servers == ["stdio server"]
    notice = format_mcp_unavailable_prompt(
        manager.failed_servers,
        server_durations=manager.failed_server_durations,
        disabled_servers=manager.disabled_servers,
    )
    assert '"stdio server" (disabled on this platform)' in notice
    assert "unreachable" not in notice
    assert spawned == []


async def test_an_agent_run_still_offers_a_stdio_server_when_the_switch_is_off(monkeypatch):
    from app.services.builtin_tools import load_mcp_tools

    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", False)
    monkeypatch.setattr("app.api.v1.helpers.build_mcp_runtime", _build_runtime)
    stdio = _server("stdio")
    composite = _Composite()

    manager = await load_mcp_tools(_DB([stdio]), [stdio.id], composite)

    assert "stdio_tool" in composite.added
    assert manager.failed_servers == []


def test_an_unreachable_server_keeps_its_notice_wording():
    from app.services.builtin_tools.loaders import format_mcp_unavailable_prompt

    notice = format_mcp_unavailable_prompt(["Remote"], disabled_servers=[])

    assert "currently unreachable" in notice
    assert "disabled on this platform" not in notice


async def test_the_public_widget_keeps_loading_the_servers_after_a_refused_one(monkeypatch):
    from app.api.v1 import public_chat

    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    spawned = _record_spawns(monkeypatch)
    monkeypatch.setattr("app.api.v1.helpers.build_mcp_runtime", _build_runtime)

    async def _connect_http(self, *, force=False):
        if self.config.transport != "stdio":
            self._tools = [ToolDefinition(name="streamable_http_tool", description="", input_schema={"type": "object"})]
            self._connected = True
            return None
        return await _real_connect(self, force=force)

    _real_connect = MCPConnection.connect
    monkeypatch.setattr(MCPConnection, "connect", _connect_http)
    composite = _Composite()

    await public_chat._add_widget_mcp_servers(
        [_server("stdio"), _server("streamable_http")],
        mcp_manager=MCPManager(),
        composite=composite,
        allow_tools=True,
        allowed_tools=None,
    )

    assert composite.added == ["streamable_http_tool"]
    assert spawned == []


async def test_the_test_button_shows_the_refusal(monkeypatch):
    from app.api.v1 import mcp_servers

    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    spawned = _record_spawns(monkeypatch)
    srv = _server("stdio")

    async def _entity(*_args: Any, **_kwargs: Any) -> Any:
        return srv

    monkeypatch.setattr(mcp_servers, "get_manageable_entity", _entity)
    monkeypatch.setattr(mcp_servers, "build_mcp_runtime", _build_runtime)

    result = await mcp_servers.test_mcp_server(str(srv.id), user=SimpleNamespace(id=uuid.uuid4()), db=_DB([]))

    assert result["status"] == "error"
    assert result["message"].startswith("Cannot start MCP server: stdio MCP servers are disabled")
    assert spawned == []


async def test_the_test_tool_button_shows_the_refusal_without_an_error_log(monkeypatch, caplog):
    from app.api.v1 import mcp_servers
    from app.api.v1.schemas.mcp_server import MCPToolTestRequest

    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    spawned = _record_spawns(monkeypatch)
    srv = _server("stdio")

    async def _entity(*_args: Any, **_kwargs: Any) -> Any:
        return srv

    monkeypatch.setattr(mcp_servers, "get_manageable_entity", _entity)
    monkeypatch.setattr(mcp_servers, "build_mcp_runtime", _build_runtime)

    with caplog.at_level("WARNING"):
        result = await mcp_servers.test_mcp_tool(
            str(srv.id), MCPToolTestRequest(tool_name="stdio_tool"), user=SimpleNamespace(id=uuid.uuid4()), db=_DB([])
        )

    assert result["status"] == "error"
    assert result["message"].startswith("Cannot start MCP server: stdio MCP servers are disabled")
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []
    assert spawned == []


def test_the_switch_is_on_unless_the_environment_turns_it_off(monkeypatch):
    monkeypatch.delenv("DISABLE_STDIO_MCP_SERVERS", raising=False)
    assert Settings().disable_stdio_mcp_servers is True
    monkeypatch.setenv("DISABLE_STDIO_MCP_SERVERS", "false")
    assert Settings().disable_stdio_mcp_servers is False


def test_the_switch_cannot_be_changed_from_the_platform():
    # Set by the deployment only, not in Settings > Access and security.
    assert "disable_stdio_mcp_servers" not in SECURITY_OPTIONS


# --- tripwire: the stdio transport is reached in one place only ----------------

_OWNER = "tools/mcp_client.py"
_STDIO_NAMES = {"stdio_client", "StdioServerParameters", "stdio"}


def _reaches_stdio(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom) and node.module:
        if node.module.startswith("mcp.client.stdio"):
            return True
        return node.module.split(".")[0] == "mcp" and any(a.name in _STDIO_NAMES for a in node.names)
    if isinstance(node, ast.Import):
        return any(a.name.startswith("mcp.client.stdio") for a in node.names)
    if isinstance(node, ast.Attribute):
        return node.attr in {"stdio_client", "StdioServerParameters"}
    return False


def test_only_the_mcp_client_reaches_the_stdio_transport():
    offenders = sorted(
        f"{name}:{node.lineno}"
        for name, module in modules()
        if name != _OWNER
        for node in walk(module)
        if _reaches_stdio(node)
    )
    assert offenders == [], f"stdio MCP transport reached outside {_OWNER}: {offenders}"


def _owner_module() -> ast.Module:
    return next(module for name, module in modules() if name == _OWNER)


def _calls(node: ast.AST, name: str) -> list[ast.Call]:
    return [n for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name]


def test_the_stdio_process_starts_only_after_the_switch_is_read():
    module = _owner_module()
    spawns = _calls(module, "stdio_client")
    assert len(spawns) == 1, "one place starts a stdio MCP server process"

    connect = next(
        fn
        for cls in module.body
        if isinstance(cls, ast.ClassDef) and cls.name == "MCPConnection"
        for fn in cls.body
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name == "connect"
    )
    assert spawns[0] in list(ast.walk(connect)), "the stdio process starts in MCPConnection.connect"

    guards = _calls(connect, "_refuse_disabled_stdio")
    assert guards, "MCPConnection.connect reads the stdio switch"
    assert min(g.lineno for g in guards) < spawns[0].lineno, "the switch is read before the process starts"


def test_the_tripwire_reads_the_mcp_client():
    # Guards the scan itself: a moved module must not leave nothing to check.
    assert relative(Path(mcp_client.__file__)) == _OWNER
