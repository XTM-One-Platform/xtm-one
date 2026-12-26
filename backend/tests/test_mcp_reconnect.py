"""A run recovers from a lost MCP connection, and says what happened to the call.

Driven through ``MCPManager.execute_tool`` over real sockets and a real
subprocess: a FastMCP server on a loopback port, behind a middleware that fails
the requests a test plans. Each call runs in a task of its own, as the agent
loop runs them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx
import pytest
import uvicorn
from mcp import ClientSession, McpError
from mcp import types as mcp_types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP

from app.tools import mcp_client
from app.tools.base import ToolCall, ToolResult

#: Far under the wait of a call whose connection is not known to be lost (its
#: whole timeout), well over what any of these exchanges takes.
_AT_ONCE = 8.0
_REMOTE = ["streamable_http", "sse"]


@pytest.fixture(autouse=True)
def counters(monkeypatch) -> dict[str, int]:
    """The Redis-backed counters, in memory."""
    seen = {"auth": 0, "connect_failures": 0}

    async def _closed(_key: str) -> bool:
        return False

    async def _noop(_key: str) -> None:
        return None

    async def _auth(_key: str) -> int:
        seen["auth"] += 1
        return 1

    async def _connect_failure(_key: str) -> int:
        seen["connect_failures"] += 1
        return 1

    monkeypatch.setattr(mcp_client, "_is_mcp_circuit_open", _closed)
    monkeypatch.setattr(mcp_client, "_record_mcp_auth_failure", _auth)
    monkeypatch.setattr(mcp_client, "_record_mcp_connection_failure", _connect_failure)
    for name in ("_close_mcp_circuit", "_reset_mcp_connection_failures", "_reset_mcp_auth_failures"):
        monkeypatch.setattr(mcp_client, name, _noop)
    return seen


class _Faults:
    """ASGI middleware: fails the JSON-RPC requests a test plans, counts all of them.

    ``plan[method]`` is consumed one entry per request of that method: an HTTP
    status, ``"drop"`` (the connection is cut with no answer), ``"break"`` (cut
    after the response started), ``"page"`` (a web page, not an MCP answer),
    ``"hang"`` (never answered) or ``None``.
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self.plan: dict[str, list[Any]] = {}
        self.always: dict[str, Any] = {}
        self.seen: list[str] = []
        self.waiting = asyncio.Event()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        method = json.loads(body).get("method", "") if body else ""
        self.seen.append(method)
        planned = self.plan.get(method)
        fault = planned.pop(0) if planned else self.always.get(method)
        if fault == "drop":
            send.__self__.transport.abort()
        elif fault == "break":
            headers = [(b"content-type", b"text/event-stream")]
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({"type": "http.response.body", "body": b": working\n\n", "more_body": True})
            send.__self__.transport.abort()
        elif fault == "page":
            headers = [(b"content-type", b"text/html")]
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({"type": "http.response.body", "body": b"<html>Sign in</html>"})
        elif fault == "hang":
            self.waiting.set()
            await receive()  # until the client hangs up
        elif fault is not None:
            await send({"type": "http.response.start", "status": fault, "headers": [(b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
        else:
            replayed = False

            async def replay() -> Any:
                nonlocal replayed
                if replayed:
                    return await receive()
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}

            await self.app(scope, replay, send)

    def count(self, method: str) -> int:
        return self.seen.count(method)


class _Server:
    """A FastMCP server on a fixed loopback port, which a test can restart."""

    def __init__(self, transport: str) -> None:
        self.transport = transport
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.running = asyncio.Event()  # set while the ``slow`` tool runs
        self.faults: _Faults = None  # type: ignore[assignment]

    @property
    def url(self) -> str:
        path = "mcp" if self.transport == "streamable_http" else "sse"
        return f"http://127.0.0.1:{self.port}/{path}"

    def _app(self) -> Any:
        mcp = FastMCP("reconnect")

        @mcp.tool()
        async def echo(text: str) -> str:
            return f"echo: {text}"

        @mcp.tool()
        async def slow(seconds: float) -> str:
            self.running.set()
            await asyncio.sleep(seconds)
            return "slept"

        return mcp.streamable_http_app() if self.transport == "streamable_http" else mcp.sse_app()

    async def start(self) -> None:
        self.faults = _Faults(self._app())
        config = uvicorn.Config(self.faults, host="127.0.0.1", port=self.port, log_config=None, lifespan="on")
        self._uvicorn = uvicorn.Server(config)
        self._task = asyncio.create_task(self._uvicorn.serve())
        async with asyncio.timeout(10):
            while not self._uvicorn.started:
                await asyncio.sleep(0.02)

    async def stop(self) -> None:
        # Cut, not drained: what a restarted container does to its clients.
        for protocol in list(self._uvicorn.server_state.connections):
            protocol.transport.abort()
        self._uvicorn.should_exit = self._uvicorn.force_exit = True
        await asyncio.wait({self._task}, timeout=10)

    async def restart(self) -> None:
        await self.stop()
        await self.start()


@asynccontextmanager
async def _serve(transport: str) -> AsyncIterator[_Server]:
    server = _Server(transport)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


_TOOLS = [
    {"name": name, "description": "", "input_schema": {"type": "object", "properties": {}}}
    for name in ("echo", "slow", "die")
]


@asynccontextmanager
async def _run(**config: Any) -> AsyncIterator[mcp_client.MCPManager]:
    """The manager of one run, which must leave no task and no thread behind."""
    manager = mcp_client.MCPManager()
    manager.register_cached_server(mcp_client.MCPServerRuntime(name="Remote", server_id="srv-6715", **config), _TOOLS)
    tasks, threads = asyncio.all_tasks(), set(threading.enumerate())
    try:
        yield manager
    finally:
        await manager.disconnect_all()
    ours = [t for t in asyncio.all_tasks() - tasks if t.get_name().startswith("mcp:") or "mcp/client" in repr(t)]
    assert ours == []
    assert [t for t in set(threading.enumerate()) - threads if "mcp" in t.name.lower()] == []


async def _call(manager: mcp_client.MCPManager, tool: str = "echo", **arguments: Any) -> ToolResult:
    call = ToolCall(id="c", name=tool, arguments=arguments or {"text": "hi"})
    return await asyncio.create_task(asyncio.wait_for(manager.execute_tool(call), _AT_ONCE))


def _assert_lost(result: ToolResult, reason: str) -> None:
    assert result.is_error
    assert "the connection to MCP server 'Remote' was lost: " in result.content
    assert reason in result.content
    assert "whether the server applied it is unknown" in result.content
    # The arguments were valid: no advice to correct them.
    assert "fix the parameters" not in result.content and "parameter reference" not in result.content


@pytest.mark.parametrize("transport", _REMOTE)
@pytest.mark.parametrize(
    ("fault", "reason"),
    [(502, "HTTP 502 Bad Gateway from http://127.0.0.1:"), (504, "HTTP 504 Gateway"), ("drop", "")],
    ids=["502", "504", "dropped"],
)
async def test_a_call_that_loses_the_connection_ends_at_once_and_the_next_one_reconnects(transport, fault, reason):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        assert (await _call(manager)).content == "echo: hi"
        server.faults.plan["tools/call"] = [fault]

        _assert_lost(await _call(manager), reason)
        assert server.faults.count("tools/call") == 2  # the failed call was sent once

        assert (await _call(manager)).content == "echo: hi"
        assert (await _call(manager)).content == "echo: hi"
        assert server.faults.count("initialize") == 2
        # The run still says that a call failed on this server.
        assert manager.unreachable_servers == ["Remote"]


async def test_a_response_that_breaks_off_ends_the_call_at_once():
    """The SDK only logs it: the call used to wait for its whole timeout."""
    async with _serve("streamable_http") as server, _run(transport="streamable_http", url=server.url) as manager:
        server.faults.plan["tools/call"] = ["break"]
        _assert_lost(await _call(manager), "the server ended its response without answering")
        assert (await _call(manager)).content == "echo: hi"
        assert server.faults.count("tools/call") == 2


async def test_an_answer_that_is_not_mcp_ends_the_call_at_once():
    """A proxy's sign-in page, for example: the call used to wait for its whole timeout."""
    async with _serve("streamable_http") as server, _run(transport="streamable_http", url=server.url) as manager:
        server.faults.plan["tools/call"] = ["page"]
        _assert_lost(await _call(manager), "content type 'text/html', which is not an MCP answer")
        assert (await _call(manager)).content == "echo: hi"
        assert server.faults.count("tools/call") == 2


@pytest.mark.parametrize("transport", _REMOTE)
async def test_a_401_on_a_call_asks_to_re_authorize_and_counts_one_auth_failure(transport, counters):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        await _call(manager)
        server.faults.plan["tools/call"] = [None, 401]
        slow = asyncio.create_task(_call(manager, "slow", seconds=60))
        await asyncio.wait_for(server.running.wait(), _AT_ONCE)

        results = [await _call(manager), await slow]

        for result in results:
            assert result.is_error
            assert "re-authorize or rotate the credential" in result.content
            assert "HTTP 401 Unauthorized" in result.content
            assert "is unknown" not in result.content
        assert counters["auth"] == 1
        assert (await _call(manager)).content == "echo: hi"


@pytest.mark.parametrize("transport", _REMOTE)
async def test_a_server_restarted_while_idle_costs_at_most_one_call(transport):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        await _call(manager)
        await server.restart()

        first = await _call(manager)
        if transport == "streamable_http":  # nothing tells this transport before a request does
            _assert_lost(first, "")
            first = await _call(manager)
        assert first.content == "echo: hi"
        assert server.faults.count("initialize") == 1


@pytest.mark.parametrize("transport", _REMOTE)
async def test_a_server_restarted_during_a_call_ends_the_call(transport):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        slow = asyncio.create_task(_call(manager, "slow", seconds=60))
        await asyncio.wait_for(server.running.wait(), _AT_ONCE)
        await server.restart()

        _assert_lost(await slow, "")
        assert (await _call(manager)).content == "echo: hi"


async def test_a_session_the_server_no_longer_knows_is_replaced():
    async with _serve("streamable_http") as server, _run(transport="streamable_http", url=server.url) as manager:
        await _call(manager)
        server.faults.plan["tools/call"] = [404]
        _assert_lost(await _call(manager), "Session terminated")
        assert (await _call(manager)).content == "echo: hi"


async def test_the_sdk_still_reports_an_ended_session_with_the_code_we_read():
    """Fails when an SDK upgrade changes the value: ``_MCP_SESSION_TERMINATED_CODE`` follows it."""
    async with (
        _serve("streamable_http") as server,
        streamable_http_client(server.url) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        server.faults.plan["tools/call"] = [404]
        with pytest.raises(McpError) as caught:
            await session.call_tool("echo", {"text": "hi"})
    assert caught.value.error.code == mcp_client._MCP_SESSION_TERMINATED_CODE
    assert mcp_client._server_unreachable(caught.value)
    # An invalid request answered by a live server is not an ended session.
    invalid = McpError(mcp_types.ErrorData(code=mcp_types.INVALID_REQUEST, message="Session terminated"))
    assert not mcp_client._server_unreachable(invalid)


@pytest.mark.parametrize("transport", _REMOTE)
async def test_a_call_cut_by_its_own_timeout_keeps_the_session(transport):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        call = ToolCall(id="c", name="slow", arguments={"seconds": 60})
        with pytest.raises(TimeoutError):
            await asyncio.create_task(asyncio.wait_for(manager.execute_tool(call), 1))
        assert (await _call(manager)).content == "echo: hi"
        assert server.faults.count("initialize") == 1
        assert manager.unreachable_servers == []


@pytest.mark.parametrize("transport", _REMOTE)
async def test_a_parallel_call_ends_with_the_connection_and_one_reconnection_follows(transport):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        slow = asyncio.create_task(_call(manager, "slow", seconds=60))
        await asyncio.wait_for(server.running.wait(), _AT_ONCE)
        server.faults.plan["tools/call"] = [502]

        _assert_lost(await _call(manager), "HTTP 502")
        _assert_lost(await slow, "HTTP 502")

        results = await asyncio.gather(_call(manager), _call(manager))
        assert [r.content for r in results] == ["echo: hi", "echo: hi"]
        assert server.faults.count("initialize") == 2


@pytest.mark.parametrize("transport", _REMOTE)
async def test_parallel_first_calls_open_one_connection(transport):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        results = await asyncio.gather(*(_call(manager) for _ in range(3)))
        assert [r.content for r in results] == ["echo: hi"] * 3
        assert server.faults.count("initialize") == 1


@pytest.mark.parametrize("transport", _REMOTE)
async def test_a_cancelled_opening_does_not_block_the_others(transport):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        server.faults.plan["initialize"] = ["hang"]
        opening = asyncio.create_task(manager.execute_tool(ToolCall(id="c", name="echo", arguments={"text": "a"})))
        await asyncio.wait_for(server.faults.waiting.wait(), _AT_ONCE)
        waiting = asyncio.create_task(_call(manager))
        await asyncio.sleep(0.05)
        opening.cancel()

        assert (await waiting).content == "echo: hi"
        assert opening.cancelled()


async def test_a_run_that_ends_before_the_opening_started_answers_the_call():
    """The holder task is cancelled before its first step: nothing would settle the call."""
    connection = mcp_client.MCPConnection(
        mcp_client.MCPServerRuntime(name="Remote", transport="streamable_http", url="http://127.0.0.1:2/mcp")
    )
    opening = asyncio.create_task(connection._open())
    while connection._link.holder is None:
        await asyncio.sleep(0)
    connection._link.end(None)
    connection._closed = True
    with pytest.raises(ConnectionError, match="the connection was closed"):
        await asyncio.wait_for(opening, _AT_ONCE)
    await connection.disconnect()


async def test_the_end_of_the_run_cuts_an_opening_and_what_waits_for_it(counters):
    async with _serve("streamable_http") as server, _run(transport="streamable_http", url=server.url) as manager:
        server.faults.plan["initialize"] = ["hang"]
        calls = [asyncio.create_task(_call(manager)) for _ in range(2)]
        await asyncio.wait_for(server.faults.waiting.wait(), _AT_ONCE)
        await manager.disconnect_all()
        results = await asyncio.gather(*calls)
        assert all(r.is_error for r in results)
        assert server.faults.count("initialize") == 1
        assert counters["connect_failures"] == 0


@pytest.mark.parametrize("transport", _REMOTE)
async def test_a_server_that_drops_every_call_stops_being_reconnected(transport):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        server.faults.always["tools/call"] = 502
        results = [await _call(manager) for _ in range(8)]

        assert all(r.is_error for r in results)
        assert server.faults.count("initialize") == mcp_client._MAX_LOSSES_IN_A_ROW
        assert "Failed to connect to MCP server 'Remote': it dropped 3 connections in a row" in results[-1].content

        # Over the pause, one more try; answered, the count starts again.
        server.faults.always.clear()
        connection = manager._connections[0]
        assert connection._paused_until - time.monotonic() > mcp_client._MCP_CIRCUIT_TTL_SECS - 60
        connection._paused_until = time.monotonic()
        assert (await _call(manager)).content == "echo: hi"
        assert connection._losses_in_a_row == 0


async def test_a_failed_reconnection_names_the_server_and_the_reason():
    async with _serve("streamable_http") as server, _run(transport="streamable_http", url=server.url) as manager:
        await _call(manager)
        server.faults.plan["tools/call"] = [502]
        await _call(manager)
        server.faults.plan["initialize"] = [503]
        result = await _call(manager)
        assert result.is_error
        assert "Failed to connect to MCP server 'Remote': HTTP 503 Service Unavailable from " in result.content


async def test_the_reason_carries_no_credential():
    async with _serve("streamable_http") as server:
        url = server.url.replace("http://", "http://user:pa55@") + "?api_key=s3cret"
        async with _run(transport="streamable_http", url=url) as manager:
            server.faults.plan["tools/call"] = [502]
            result = await _call(manager)
    assert "HTTP 502 Bad Gateway" in result.content
    assert "pa55" not in result.content and "s3cret" not in result.content and "api_key" not in result.content


@pytest.mark.parametrize("transport", _REMOTE)
async def test_an_error_the_tool_answers_keeps_the_session(transport):
    async with _serve(transport) as server, _run(transport=transport, url=server.url) as manager:
        answered = await _call(manager, "echo", unknown="x")
        assert "validation error" in answered.content
        assert (await _call(manager)).content == "echo: hi"
        assert server.faults.count("initialize") == 1
        assert manager.unreachable_servers == []


async def test_a_tool_the_server_stopped_listing_is_still_answered_by_it():
    """``die`` was offered from the cached list; this server does not have it."""
    async with _serve("streamable_http") as server, _run(transport="streamable_http", url=server.url) as manager:
        await _call(manager)
        assert "Unknown tool: die" in (await _call(manager, "die")).content


async def test_a_failure_while_formatting_the_result_is_not_a_lost_connection(monkeypatch):
    async with _serve("streamable_http") as server, _run(transport="streamable_http", url=server.url) as manager:

        def _broken(_text: str) -> str:
            raise ConnectionError("store down")

        with monkeypatch.context() as patched:
            patched.setattr(mcp_client, "_sanitize_output", _broken)
            result = await _call(manager)
        assert result.is_error and "was lost" not in result.content
        assert (await _call(manager)).content == "echo: hi"
        assert server.faults.count("initialize") == 1
        assert manager.unreachable_servers == []


async def test_a_resource_read_that_loses_the_connection_says_so():
    async with _serve("streamable_http") as server, _run(transport="streamable_http", url=server.url) as manager:
        conn = manager._connections[0]
        conn._resource_links["file:///a.txt"] = mcp_types.ResourceLink(
            type="resource_link", name="a", uri="file:///a.txt"
        )
        server.faults.plan["resources/read"] = [502]
        arguments = {"uri": "file:///a.txt"}
        _assert_lost(await _call(manager, mcp_client.READ_RESOURCE_TOOL_NAME, **arguments), "HTTP 502")
        # The next read reconnects and gets the server's own answer.
        result = await _call(manager, mcp_client.READ_RESOURCE_TOOL_NAME, **arguments)
        assert "could not read 'file:///a.txt'" in result.content and "Unknown resource" in result.content


_STDIO_SERVER = """
import os
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("local")

@mcp.tool()
def echo(text: str) -> str:
    return f"echo: {text} from {os.getpid()}"

@mcp.tool()
def die() -> str:
    os._exit(3)

mcp.run()
"""


async def test_a_stdio_server_whose_process_ends_is_started_again(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_client._config.settings, "disable_stdio_mcp_servers", False)
    script = tmp_path / "server.py"
    script.write_text(_STDIO_SERVER)
    async with _run(transport="stdio", command=sys.executable, args=[str(script)]) as manager:

        async def _pid() -> int:
            # A process start, then the imports of the SDK.
            result = await asyncio.wait_for(
                manager.execute_tool(ToolCall(id="c", name="echo", arguments={"text": "hi"})), 60
            )
            assert not result.is_error, result.content
            return int(result.content.rsplit(" ", 1)[1])

        first = await _pid()
        _assert_lost(await _call(manager, "die", now=True), "onnection")
        second = await _pid()
        assert second != first
    for pid in (first, second):
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            state = await anyio.Path(f"/proc/{pid}/stat").read_text()
            assert state.rsplit(")", 1)[1].split()[0] == "Z"


@pytest.mark.parametrize(
    "exc",
    [anyio.ClosedResourceError(), anyio.BrokenResourceError(), RuntimeError(), httpx.ReadTimeout("")],
    ids=lambda exc: type(exc).__name__,
)
def test_the_error_of_a_call_always_names_a_cause(exc):
    for error in (exc, mcp_client.MCPConnectionLostError("Remote", exc, first_report=True)):
        first_line = mcp_client._build_mcp_error_message("lookup", error, None).splitlines()[0]
        assert type(exc).__name__ in first_line
