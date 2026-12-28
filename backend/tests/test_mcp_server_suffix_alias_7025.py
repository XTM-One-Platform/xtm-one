"""A server tool called with the server suffix it does not carry runs on that server, or nowhere (#7025).

Only a server tool a platform tool shadows is offered as ``<name>__<server slug>``
(#3946); a model that sees some suffixed suffixes the others alike. The suffixed
name runs the one tool of the one server it can mean, and is refused otherwise:
a write on the wrong instance is worse than a refusal.
"""

import itertools
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.builtin_tools import load_mcp_tools
from app.tools.agent_loop import _build_tool_surface
from app.tools.base import (
    CompositeToolExecutor,
    ScopedToolExecutor,
    ToolCall,
    ToolDefinition,
    ToolExecutor,
    ToolResult,
    shadowed_server_tool_name,
)
from app.tools.mcp_client import MCPConnection, MCPManager, MCPServerRuntime
from app.tools.tool_gating import build_tool_gate

OPS = "mcp:[Ops] Other instance (MCP)"
LAB = "mcp:[Lab] Test instance (MCP)"
#: Two names the 24-character cut makes one slug.
PARIS = "mcp:[Office] Customer platform Paris (MCP)"
LONDON = "mcp:[Office] Customer platform London (MCP)"


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute_tool(self, call: ToolCall) -> ToolResult:
        self.calls.append(call.name)
        return ToolResult(tool_call_id=call.id, content="ok")


def _tools(source: str, *names: str) -> list[ToolDefinition]:
    return [ToolDefinition(name=name, description=f"{name} doc", source=source) for name in names]


def _compose(*batches: tuple[str, tuple[str, ...]]) -> tuple[CompositeToolExecutor, dict[str, _Recorder]]:
    composite = CompositeToolExecutor()
    recorders = {source: _Recorder() for source, _ in batches}
    for source, names in batches:
        composite.add_tools(_tools(source, *names), cast(ToolExecutor, recorders[source]))
    return composite, recorders


def _both(composite: CompositeToolExecutor) -> list[ToolExecutor]:
    return [composite, cast(ToolExecutor, ScopedToolExecutor(composite, composite.all_tools))]


async def _call(executor: ToolExecutor, name: str) -> ToolResult:
    return await executor.execute_tool(ToolCall(id="c", name=name, arguments={}))


def _orders(*batches: tuple[str, tuple[str, ...]]) -> list[Any]:
    return [pytest.param(order, id="-".join(s[:12] for s, _ in order)) for order in itertools.permutations(batches)]


@pytest.mark.parametrize(
    "batches", _orders(("builtin", ("get_agent", "only_here")), (OPS, ("get_agent", "list_cases")))
)
async def test_the_suffixed_name_runs_on_the_server_it_names(batches: Any) -> None:
    for index in (0, 1):
        composite, ran = _compose(*batches)
        executor = _both(composite)[index]

        assert not (await _call(executor, shadowed_server_tool_name("list_cases", OPS))).is_error
        assert ran[OPS].calls == ["list_cases"]

        # A clash keeps its behaviour: the plain name is the platform's, the suffixed one the server's.
        await _call(executor, "get_agent")
        await _call(executor, shadowed_server_tool_name("get_agent", OPS))
        assert ran["builtin"].calls == ["get_agent"]
        assert ran[OPS].calls == ["list_cases", "get_agent"]

        # The server has no such tool: the platform's own is never run in its place.
        assert (await _call(executor, shadowed_server_tool_name("only_here", OPS))).is_error
        assert ran["builtin"].calls == ["get_agent"]


def test_the_alias_is_never_offered() -> None:
    composite, _ = _compose((OPS, ("list_cases",)))
    assert [t.name for t in composite.all_tools] == ["list_cases"]
    assert [t.name for t in _build_tool_surface(composite.all_tools).effective_tools or []] == ["list_cases"]


@pytest.mark.parametrize("batches", _orders(("builtin", ("get_agent",)), (OPS, ("get_agent", "list_cases"))))
async def test_a_removed_or_denied_server_tool_is_refused_not_replaced_by_the_platforms(batches: Any) -> None:
    suffixed = shadowed_server_tool_name("get_agent", OPS)
    composite, ran = _compose(*batches)
    denied = cast(
        ToolExecutor,
        ScopedToolExecutor(composite, [t for t in composite.all_tools if t.name not in (suffixed, "list_cases")]),
    )
    assert (await _call(denied, suffixed)).is_error
    assert (await _call(denied, shadowed_server_tool_name("list_cases", OPS))).is_error

    composite.remove_tools([suffixed, "list_cases"])
    for executor in _both(composite):
        assert (await _call(executor, suffixed)).is_error
        assert (await _call(executor, shadowed_server_tool_name("list_cases", OPS))).is_error
    assert ran["builtin"].calls == [] and ran[OPS].calls == []


@pytest.mark.parametrize("batches", _orders((OPS, ("update_case",)), (LAB, ("update_case",))))
async def test_a_tool_another_server_replaced_is_not_reached_by_the_first_servers_suffix(batches: Any) -> None:
    composite, ran = _compose(*batches)
    replaced, kept = batches[0][0], batches[1][0]
    for executor in _both(composite):
        assert (await _call(executor, shadowed_server_tool_name("update_case", replaced))).is_error
        assert not (await _call(executor, shadowed_server_tool_name("update_case", kept))).is_error
    assert ran[replaced].calls == []
    assert ran[kept].calls == ["update_case", "update_case"]


@pytest.mark.parametrize("batches", _orders((PARIS, ("read_case",)), (LONDON, ("update_case",)), ("builtin", ("x",))))
async def test_a_suffix_two_servers_share_names_neither(batches: Any) -> None:
    assert shadowed_server_tool_name("a", PARIS) == shadowed_server_tool_name("a", LONDON)
    composite, ran = _compose(*batches)
    for executor in _both(composite):
        for name in ("read_case", "update_case"):
            assert (await _call(executor, shadowed_server_tool_name(name, PARIS))).is_error
            assert not (await _call(executor, name)).is_error, "the offered name still runs"
    assert ran[PARIS].calls == ["read_case"] * 2 and ran[LONDON].calls == ["update_case"] * 2


async def test_two_names_that_differ_by_word_order_share_their_suffix() -> None:
    composite, _ = _compose(("mcp:Paris Office", ("read_case",)), ("mcp:Office Paris", ("update_case",)))
    for executor in _both(composite):
        assert (await _call(executor, "read_case__paris_office")).is_error
        assert (await _call(executor, "update_case__paris_office")).is_error


async def test_a_declared_suffix_wins_over_a_platform_tool_with_the_same_words() -> None:
    composite, ran = _compose(("integration:jira", ("search_jira_issues",)), ("mcp:Jira", ("search_issues",)))
    for executor in _both(composite):
        await _call(executor, "search_issues__jira")
    assert ran["mcp:Jira"].calls == ["search_issues"] * 2
    assert ran["integration:jira"].calls == []


async def test_a_name_the_cap_cuts_has_no_alias() -> None:
    long = "x" * 60
    composite, ran = _compose((OPS, (long + "a",)))
    for executor in _both(composite):
        assert (await _call(executor, shadowed_server_tool_name(long + "a", OPS))).is_error
    assert ran[OPS].calls == []


async def test_a_dotted_name_answers_to_the_suffix_of_the_name_the_model_sees() -> None:
    composite, ran = _compose(("mcp:Wiki", ("page.read",)))
    surface = _build_tool_surface(composite.all_tools)
    assert surface.name_map["page_read__wiki"] == "page.read"
    await _call(composite, "page_read__wiki")
    assert ran["mcp:Wiki"].calls == ["page.read"]

    # Two tools of the server read the same once sanitised: neither is guessed.
    ambiguous, ran = _compose(("mcp:Wiki", ("page.read", "page_read")))
    assert (await _call(ambiguous, "page_read__wiki")).is_error
    assert ran["mcp:Wiki"].calls == []


async def test_a_tool_that_really_has_the_suffixed_name_is_the_one_run() -> None:
    composite, ran = _compose(("mcp:Wiki", ("read",)), ("custom", ("read__wiki",)))
    scoped = ScopedToolExecutor(composite, [t for t in composite.all_tools if t.name != "read__wiki"])
    assert (await _call(cast(ToolExecutor, scoped), "read__wiki")).is_error, "denied, never its near namesake"
    await _call(composite, "read__wiki")
    assert ran["custom"].calls == ["read__wiki"] and ran["mcp:Wiki"].calls == []


async def test_the_approval_gate_decides_on_the_plain_name() -> None:
    composite, _ = _compose((OPS, ("update_case",)))
    seen: list[str] = []
    composite.set_approval_gate(lambda call: seen.append(call.name))
    await _call(composite, shadowed_server_tool_name("update_case", OPS))
    assert seen and set(seen) == {"update_case"}


def test_load_tools_accepts_the_suffixed_name() -> None:
    names = tuple(f"tool_{i}" for i in range(6))
    composite, _ = _compose((OPS, names), (LAB, ("other",)))
    surface = _build_tool_surface(composite.all_tools)
    gate = build_tool_gate(
        surface.effective_tools or [], enabled=True, min_tools=1, max_visible=3, resolver=surface.name_map.resolver
    )
    assert gate is not None

    result = gate.reveal([], [shadowed_server_tool_name("tool_4", OPS), shadowed_server_tool_name("other", OPS)])

    assert result.loaded == ["tool_4"]
    assert result.unknown_tools == [shadowed_server_tool_name("other", OPS)]


# --- the real loader and manager -------------------------------------------


#: The calls that reached a connection: (server name, tool name).
_Ran = list[tuple[str, str]]


class _DB:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    async def execute(self, _query: Any) -> Any:
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self._rows))

    def in_transaction(self) -> bool:
        return False


def _server(name: str, *tools: str, transport: str = "streamable_http") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name.removeprefix("mcp:"),
        transport=transport,
        discovered_tools=[{"name": t, "description": t} for t in tools],
        enabled=True,
    )


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def _runtime(srv: Any, *_args: Any) -> MCPServerRuntime:
        return MCPServerRuntime(name=srv.name, transport=srv.transport, url="http://x.test/mcp", server_id=str(srv.id))

    async def _execute(self: MCPConnection, call: ToolCall) -> ToolResult:
        calls.append((self.config.name, call.name))
        return ToolResult(tool_call_id=call.id, content="ok")

    monkeypatch.setattr("app.api.v1.helpers.build_mcp_runtime", _runtime)
    monkeypatch.setattr("app.services.mcp_user_credentials.is_per_user", lambda _srv: False)
    monkeypatch.setattr(MCPConnection, "execute_tool", _execute)
    return calls


async def _load(composite: CompositeToolExecutor, *servers: Any, allowed: dict[str, list[str]] | None = None) -> None:
    manager = await load_mcp_tools(cast(Any, _DB(list(servers))), [s.id for s in servers], composite, allowed)
    assert isinstance(manager, MCPManager)


@pytest.mark.parametrize("reverse", [False, True])
async def test_a_tool_name_two_servers_offer_runs_on_the_server_its_definition_names(ran: _Ran, reverse: bool) -> None:
    servers = [_server(OPS, "update_case", "get_agent"), _server(LAB, "update_case", "get_agent")]
    if reverse:
        servers.reverse()
    composite = CompositeToolExecutor()
    composite.add_tools(_tools("builtin", "get_agent"), cast(ToolExecutor, _Recorder()))
    await _load(composite, *servers)
    last = servers[-1].name

    await _call(composite, "update_case")
    await _call(composite, shadowed_server_tool_name("update_case", f"mcp:{last}"))
    for source in (OPS, LAB):
        await _call(composite, shadowed_server_tool_name("get_agent", source))

    assert composite.get_tool_source("update_case") == f"mcp:{last}"
    assert ran == [
        (last, "update_case"),
        (last, "update_case"),
        (OPS.removeprefix("mcp:"), "get_agent"),
        (LAB.removeprefix("mcp:"), "get_agent"),
    ]


async def test_a_tool_one_servers_scope_leaves_out_never_runs_there(ran: _Ran) -> None:
    ops, lab = _server(OPS, "update_case", "read_case"), _server(LAB, "update_case")
    composite = CompositeToolExecutor()
    await _load(composite, ops, lab, allowed={str(ops.id): ["read_case"]})

    await _call(composite, "update_case")
    assert (await _call(composite, shadowed_server_tool_name("update_case", OPS))).is_error
    assert ran == [(lab.name, "update_case")]


@pytest.mark.parametrize("london", ["no_tool_allowed", "not_loaded", "same_name"])
async def test_a_bound_server_that_offers_nothing_still_makes_the_suffix_uncertain(
    ran: _Ran, monkeypatch: pytest.MonkeyPatch, london: str
) -> None:
    monkeypatch.setattr("app.tools.mcp_client.stdio_mcp_servers_disabled", lambda: True)
    paris = _server(PARIS, "update_case")
    other = _server(
        PARIS if london == "same_name" else LONDON,
        "read_case",
        transport="stdio" if london == "not_loaded" else "streamable_http",
    )
    composite = CompositeToolExecutor()
    await _load(composite, paris, other, allowed={str(other.id): []} if london == "no_tool_allowed" else None)

    for executor in _both(composite):
        assert (await _call(executor, shadowed_server_tool_name("update_case", PARIS))).is_error
    assert ran == []


async def test_the_widget_runs_each_servers_tools_on_that_server(ran: _Ran, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1.public_chat import _add_widget_mcp_servers

    async def _connect(self: MCPConnection, *, force: bool = False) -> None:
        self._tools = _tools(f"mcp:{self.config.name}", "update_case")

    monkeypatch.setattr(MCPConnection, "connect", _connect)
    composite = CompositeToolExecutor()
    await _add_widget_mcp_servers(
        [_server(OPS), _server(LAB)],
        mcp_manager=MCPManager(),
        composite=composite,
        allow_tools=True,
        allowed_tools=None,
    )

    await _call(composite, shadowed_server_tool_name("update_case", LAB))
    assert (await _call(composite, shadowed_server_tool_name("update_case", OPS))).is_error
    assert ran == [(LAB.removeprefix("mcp:"), "update_case")]
