"""``DISABLE_STDIO_MCP_SERVERS``: no stdio MCP server process starts when it is set.

The switch is read where the process is spawned (``MCPConnection.connect``),
so it holds for every path that runs a server - test, refresh, chat,
assignments, the saved servers included - and for any path added later: the
tripwire below fails when stdio is reached anywhere else.
"""

from __future__ import annotations

import ast
import uuid
from itertools import pairwise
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


# --- writing a stdio server while the switch is on ------------------------


def test_the_shared_check_refuses_stdio_only_while_the_switch_is_on(monkeypatch):
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    assert mcp_client.stdio_server_refusal("stdio") == mcp_client.STDIO_DISABLED_MESSAGE
    assert mcp_client.stdio_server_refusal("streamable_http") is None
    assert mcp_client.stdio_server_refusal("sse") is None
    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", False)
    assert mcp_client.stdio_server_refusal("stdio") is None


async def test_the_form_refuses_a_new_stdio_server(monkeypatch):
    from fastapi import HTTPException

    from app.api.v1 import mcp_servers
    from app.api.v1.schemas.mcp_server import MCPServerCreate

    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    body = MCPServerCreate(name="Local", transport="stdio", command="node")

    with pytest.raises(HTTPException) as refused:
        await mcp_servers.create_mcp_server(
            body, request=None, user=SimpleNamespace(id=uuid.uuid4(), is_admin=False), db=_DB([]), _agentic_gate=None
        )

    assert refused.value.status_code == 422
    assert refused.value.detail == mcp_client.STDIO_DISABLED_MESSAGE


async def test_the_form_refuses_switching_a_server_to_stdio(monkeypatch):
    from fastapi import HTTPException

    from app.api.v1 import mcp_servers
    from app.api.v1.schemas.mcp_server import MCPServerUpdate

    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    srv = _server("streamable_http")

    async def _entity(*_args: Any, **_kwargs: Any) -> Any:
        return srv

    async def _groups(*_args: Any, **_kwargs: Any) -> list[str]:
        return []

    monkeypatch.setattr(mcp_servers, "get_manageable_entity", _entity)
    monkeypatch.setattr(mcp_servers, "get_user_group_ids", _groups)

    with pytest.raises(HTTPException) as refused:
        await mcp_servers.update_mcp_server(
            str(srv.id),
            MCPServerUpdate(transport="stdio", command="node"),
            request=None,
            user=SimpleNamespace(id=uuid.uuid4(), is_admin=False),
            db=_DB([]),
        )

    assert refused.value.status_code == 422
    assert srv.transport == "streamable_http"


async def test_an_export_bundle_of_a_stdio_server_is_refused(monkeypatch):
    from fastapi import HTTPException

    from app.api.v1 import mcp_servers
    from app.api.v1.schemas.mcp_server import ImportMCPServerRequest

    monkeypatch.setattr(settings, "disable_stdio_mcp_servers", True)
    body = ImportMCPServerRequest(version=1, mcp_server={"name": "Local", "transport": "stdio", "command": "node"})

    with pytest.raises(HTTPException) as refused:
        await mcp_servers.import_mcp_server(
            body, request=None, user=SimpleNamespace(id=uuid.uuid4(), is_admin=False), db=_DB([])
        )

    assert refused.value.status_code == 422


_GUARDS = {"stdio_server_refusal", "_refuse_disabled_stdio"}


def _innermost_functions(module: ast.Module) -> list[ast.AST]:
    return [n for n in walk(module) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _names_called(node: ast.AST) -> set[str]:
    called: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            if isinstance(n.func, ast.Name):
                called.add(n.func.id)
            elif isinstance(n.func, ast.Attribute):
                called.add(n.func.attr)
    return called


def _calls_of(fn: ast.AST, names: set[str]) -> list[ast.Call]:
    """Calls to *names* in *fn* itself, not in a function nested in it, by line."""
    nested = {
        id(x)
        for f in ast.walk(fn)
        if f is not fn and isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
        for x in ast.walk(f)
    }
    found = []
    for n in ast.walk(fn):
        if id(n) in nested or not isinstance(n, ast.Call):
            continue
        name = n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else None
        if name in names:
            found.append(n)
    return sorted(found, key=lambda n: (n.lineno, n.col_offset))


def test_every_mcp_server_built_is_checked_first():
    # The bug class: a new path that saves an MCP server (an import, a copy,
    # a builder tool) without the check would save stdio servers that can
    # never start. Each MCPServer(...) is preceded, in its function and after
    # the previous MCPServer(...), by a call to the check.
    unguarded = []
    for name, module in modules():
        for fn in _innermost_functions(module):
            builds = _calls_of(fn, {"MCPServer"})
            guards = [g.lineno for g in _calls_of(fn, _GUARDS)]
            previous = fn.lineno
            for build in builds:
                if not any(previous <= line < build.lineno for line in guards):
                    unguarded.append(f"{name}:{build.lineno} {fn.name}")
                previous = build.lineno
    assert unguarded == [], f"MCPServer built without stdio_server_refusal before it: {unguarded}"


def test_the_creation_scan_finds_the_known_writers():
    # Guards the scan itself: it must see the writers it is meant to check.
    found = set()
    for name, module in modules():
        for fn in _innermost_functions(module):
            if any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "MCPServer"
                for n in ast.walk(fn)
            ):
                found.add(f"{name}:{fn.name}")
    assert {
        "api/v1/mcp_servers.py:create_mcp_server",
        "api/v1/mcp_servers.py:import_mcp_config",
        "api/v1/mcp_servers.py:import_mcp_server",
        "services/builtin_tools/agent_builder.py:_create_mcp_server",
        "api/v1/agent_import.py:create_agent_from_bundle",
        "api/v1/public_catalog.py:add_catalog_item_to_account",
    } <= found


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

    # connect -> _open -> _hold (the task that holds the connection) -> _enter_contexts.
    methods = {
        fn.name: fn
        for cls in module.body
        if isinstance(cls, ast.ClassDef) and cls.name == "MCPConnection"
        for fn in cls.body
        if isinstance(fn, ast.AsyncFunctionDef)
    }
    assert spawns[0] in list(ast.walk(methods["_enter_contexts"])), "_enter_contexts starts the stdio process"
    path = ["connect", "_open", "_hold", "_enter_contexts"]
    for caller, callee in pairwise(path):
        callers = [
            name
            for name, fn in methods.items()
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == callee
        ]
        assert callers == [caller], f"only MCPConnection.{caller} reaches {callee}"

    connect = methods["connect"]
    guards = _calls(connect, "_refuse_disabled_stdio")
    assert guards, "MCPConnection.connect reads the stdio switch"
    opens = [n for n in ast.walk(connect) if isinstance(n, ast.Attribute) and n.attr == "_open"]
    assert min(g.lineno for g in guards) < min(n.lineno for n in opens), "the switch is read before the process starts"


def test_the_tripwire_reads_the_mcp_client():
    # Guards the scan itself: a moved module must not leave nothing to check.
    assert relative(Path(mcp_client.__file__)) == _OWNER
