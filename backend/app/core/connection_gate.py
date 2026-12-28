# SPDX-License-Identifier: Apache-2.0

"""A loopback SOCKS5 server that opens a browser's connections to checked addresses.

Launched with :attr:`ConnectionGate.server` as its proxy, Chromium resolves no
name: it hands the gate the host of every connection it needs (HTTP, HTTPS,
WebSocket), and the gate resolves it once, asks the policy about every address
and connects to a checked one
(:func:`app.core.pinned_transport.open_checked_connection`). TLS stays between
the browser and the server: the gate relays bytes and reads none.

One gate per browser, started in the event loop that drives it and closed with
it. It listens on 127.0.0.1 only, on a port the system picks.

Where the environment names an outbound proxy, that proxy resolves and
connects, so there is no address to check here and Chromium keeps using it:
:func:`gate_for` then answers ``None``.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import struct
from collections.abc import Callable
from typing import Any

import httpcore

from app.core.destination_policy import IPAddress
from app.core.pinned_request import environment_proxy_variables
from app.core.pinned_transport import PolicyRefusal, Resolver, open_checked_connection, system_resolve

logger = logging.getLogger(__name__)

#: Why a connection to *host* may not go to *address*, or ``None``.
HostAddressCheck = Callable[[str, IPAddress], str | None]

#: The longest a connection attempt lasts, name resolution apart. A browser gives up later than this by itself.
CONNECT_TIMEOUT_SECONDS = 30.0
_HANDSHAKE_TIMEOUT_SECONDS = 10.0
_CHUNK = 64 * 1024

_VERSION = 5
_NO_AUTHENTICATION = 0
_NO_ACCEPTABLE_METHOD = 0xFF
_CONNECT = 1
_IPV4, _NAME, _IPV6 = 1, 3, 4
# Reply codes (RFC 1928, section 6).
_SUCCEEDED, _NOT_ALLOWED, _HOST_UNREACHABLE, _COMMAND_NOT_SUPPORTED = 0, 2, 4, 7


async def _resolve_as_a_browser(host: str, port: int) -> list[Any]:
    """The system's answer, but for ``localhost`` and ``*.localhost``: loopback without a lookup (RFC 6761), as
    Chromium reads them, whatever the system's resolver knows of them."""
    if host == "localhost" or host.endswith(".localhost"):
        return [(None, None, None, "", (address, port)) for address in ("127.0.0.1", "::1")]
    return await system_resolve(host, port)


def _reply(code: int) -> bytes:
    return struct.pack("!BBBB4sH", _VERSION, code, 0, _IPV4, b"\0\0\0\0", 0)


class ConnectionGate:
    """The SOCKS5 server of one browser; *check* judges each address it would connect to."""

    def __init__(self, check: HostAddressCheck, *, resolve: Resolver | None = None) -> None:
        self._check = check
        self._resolve = resolve
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)

    @property
    def server(self) -> str:
        """The proxy URL to launch the browser with."""
        if self._server is None:
            raise RuntimeError("the connection gate is not started")
        return f"socks5://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def close(self) -> None:
        """Stop listening and drop every connection still open."""
        if self._server is not None:
            self._server.close()
        connections = list(self._connections)
        for connection in connections:
            connection.cancel()
        await asyncio.gather(*connections, return_exceptions=True)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._connections.add(task)
        try:
            await self._handle(reader, writer)
        except (OSError, EOFError, TimeoutError, httpcore.NetworkError, httpcore.TimeoutException) as exc:
            logger.debug("Browser connection ended: %s", type(exc).__name__)
        finally:
            if task is not None:
                self._connections.discard(task)
            writer.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with asyncio.timeout(_HANDSHAKE_TIMEOUT_SECONDS):
            destination = await self._destination(reader, writer)
        if destination is None:
            return
        host, port = destination
        try:
            stream = await open_checked_connection(
                host,
                port,
                lambda address: self._check(host, address),
                timeout=CONNECT_TIMEOUT_SECONDS,
                resolve=self._resolve or _resolve_as_a_browser,
            )
        except PolicyRefusal:
            writer.write(_reply(_NOT_ALLOWED))
            await writer.drain()
            return
        except (httpcore.ConnectError, httpcore.ConnectTimeout):
            writer.write(_reply(_HOST_UNREACHABLE))
            await writer.drain()
            return
        try:
            writer.write(_reply(_SUCCEEDED))
            await writer.drain()
            await _relay(reader, writer, stream)
        finally:
            with contextlib.suppress(Exception):
                await stream.aclose()

    async def _destination(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> tuple[str, int] | None:
        """The host and port the browser asks for, ``None`` once a request the gate does not serve is answered."""
        version, count = await reader.readexactly(2)
        methods = await reader.readexactly(count)
        if version != _VERSION or _NO_AUTHENTICATION not in methods:
            writer.write(bytes((_VERSION, _NO_ACCEPTABLE_METHOD)))
            await writer.drain()
            return None
        writer.write(bytes((_VERSION, _NO_AUTHENTICATION)))
        await writer.drain()
        _version, command, _reserved, kind = await reader.readexactly(4)
        if kind == _NAME:
            (length,) = await reader.readexactly(1)
            host = (await reader.readexactly(length)).decode("ascii", errors="replace").lower().rstrip(".")
        elif kind in (_IPV4, _IPV6):
            host = str(ipaddress.ip_address(await reader.readexactly(4 if kind == _IPV4 else 16)))
        else:
            return None
        port = int.from_bytes(await reader.readexactly(2))
        if command != _CONNECT or not host:
            writer.write(_reply(_COMMAND_NOT_SUPPORTED))
            await writer.drain()
            return None
        return host, port


async def _relay(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, stream: httpcore.AsyncNetworkStream
) -> None:
    """Copy bytes both ways until either side closes."""

    async def to_server() -> None:
        while data := await reader.read(_CHUNK):
            await stream.write(data)

    async def to_browser() -> None:
        while data := await stream.read(_CHUNK):
            writer.write(data)
            await writer.drain()

    ways = [asyncio.ensure_future(to_server()), asyncio.ensure_future(to_browser())]
    try:
        await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for way in ways:
            way.cancel()
        await asyncio.gather(*ways, return_exceptions=True)


async def gate_for(check: HostAddressCheck) -> ConnectionGate | None:
    """A started gate, or ``None`` where an outbound proxy of the environment makes the connections."""
    if environment_proxy_variables():
        return None
    gate = ConnectionGate(check)
    await gate.start()
    return gate


def launch_options(gate: ConnectionGate | None) -> dict[str, Any]:
    """The ``chromium.launch`` options that send every connection through *gate*, loopback names included."""
    return {} if gate is None else {"proxy": {"server": gate.server, "bypass": "<-loopback>"}}
