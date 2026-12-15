"""A server tool a platform tool shadows stays reachable under a server-suffixed name (#3946).

#46 keeps the platform tool's name (an agent's own ``update_integration`` never
goes to another instance); before #3946 the server tool was dropped, so an
agent binding another instance's ``/mcp/xtm`` could not configure it at all.
"""

import asyncio
from typing import cast

from app.tools.base import (CompositeToolExecutor, ToolCall, ToolDefinition,
                            ToolExecutor, ToolResult,
                            shadowed_server_tool_name)


class _Recorder:
    def __init__(self, label: str) -> None:
        self.label = label
        self.calls: list[ToolCall] = []

    async def execute_tool(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        return ToolResult(tool_call_id=call.id, content=f"{self.label}:{call.name}:{call.arguments}")


def _tool(name: str, source: str) -> ToolDefinition:
    return ToolDefinition(name=name, description=f"{name} doc", source=source)


SERVER = "mcp:[Ops] Other instance XTM One (MCP)"


def _composite() -> tuple[CompositeToolExecutor, _Recorder, _Recorder]:
    composite = CompositeToolExecutor()
    builtin, server = _Recorder("builtin"), _Recorder("server")
    composite.add_tools([_tool("update_integration", "builtin")], cast(ToolExecutor, builtin))
    composite.add_tools(
        [_tool("update_integration", SERVER), _tool("list_findings", SERVER)], cast(ToolExecutor, server)
    )
    return composite, builtin, server


def test_the_suffixed_name_is_the_server_slug_capped_at_64() -> None:
    assert shadowed_server_tool_name("update_integration", SERVER) == "update_integration__ops_other_instance_xtm"
    long = shadowed_server_tool_name("x" * 80, "mcp:Wiki")
    assert len(long) == 64 and long.endswith("__wiki")


def test_the_platform_tool_keeps_its_name_and_the_server_tool_is_offered_suffixed() -> None:
    composite, _, _ = _composite()
    alias = shadowed_server_tool_name("update_integration", SERVER)

    names = [d.name for d in composite.all_tools]
    assert names.count("update_integration") == 1
    assert composite.get_tool_source("update_integration") == "builtin"
    assert alias in names
    assert composite.get_tool_source(alias) == SERVER
    definition = composite.get_tool_definition(alias)
    assert definition is not None and "its own update_integration" in definition.description
    assert "list_findings" in names, "a server tool with no platform namesake keeps its name"


def test_a_suffixed_call_reaches_the_server_under_its_own_name() -> None:
    composite, builtin, server = _composite()
    alias = shadowed_server_tool_name("update_integration", SERVER)

    result = asyncio.run(composite.execute_tool(ToolCall(id="c1", name=alias, arguments={"integration_id": "i"})))

    assert not result.is_error, result.content
    assert [c.name for c in server.calls] == ["update_integration"]
    assert server.calls[0].arguments == {"integration_id": "i"}
    assert builtin.calls == []


def test_the_plain_name_still_runs_the_platform_tool() -> None:
    composite, builtin, server = _composite()

    asyncio.run(composite.execute_tool(ToolCall(id="c2", name="update_integration", arguments={})))

    assert [c.name for c in builtin.calls] == ["update_integration"]
    assert server.calls == []


def _server_first() -> tuple[CompositeToolExecutor, _Recorder, _Recorder]:
    """The assignment order (#3946 reopen): the MCP servers load before the platform tools."""
    composite = CompositeToolExecutor()
    builtin, server = _Recorder("builtin"), _Recorder("server")
    composite.add_tools(
        [_tool("update_integration", SERVER), _tool("list_organization_syncs", SERVER)],
        cast(ToolExecutor, server),
    )
    composite.add_tools(
        [_tool("update_integration", "builtin"), _tool("list_organization_syncs", "builtin")],
        cast(ToolExecutor, builtin),
    )
    return composite, builtin, server


def test_a_server_tool_loaded_first_is_moved_to_its_suffixed_name_not_dropped() -> None:
    composite, _, _ = _server_first()
    names = [d.name for d in composite.all_tools]

    for name in ("update_integration", "list_organization_syncs"):
        alias = shadowed_server_tool_name(name, SERVER)
        assert names.count(name) == 1
        assert composite.get_tool_source(name) == "builtin"
        assert alias in names
        assert composite.get_tool_source(alias) == SERVER


def test_server_first_calls_reach_the_instance_their_name_says() -> None:
    composite, builtin, server = _server_first()
    alias = shadowed_server_tool_name("list_organization_syncs", SERVER)

    asyncio.run(composite.execute_tool(ToolCall(id="c3", name=alias, arguments={})))
    asyncio.run(composite.execute_tool(ToolCall(id="c4", name="list_organization_syncs", arguments={})))

    assert [c.name for c in server.calls] == ["list_organization_syncs"]
    assert [c.name for c in builtin.calls] == ["list_organization_syncs"]


def test_binding_the_server_again_does_not_duplicate_the_suffixed_tool() -> None:
    composite, _, server = _composite()
    composite.add_tools([_tool("update_integration", SERVER)], cast(ToolExecutor, server))

    alias = shadowed_server_tool_name("update_integration", SERVER)
    assert [d.name for d in composite.all_tools].count(alias) == 1
