"""The connection gate: a browser's connections open on checked addresses only.

They speak SOCKS5 to a real gate on loopback, no network: the resolver is a
double. ``test_connection_gate_chromium.py`` drives a real browser through it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import struct
from collections.abc import AsyncIterator

import pytest

from app.core import connection_gate
from app.core.connection_gate import ConnectionGate
from app.core.destination_policy import forbidden_address_reason
from app.services.browser_profiles import browser
from app.services.browser_profiles.browser import TargetPolicy

PUBLIC = "93.184.216.34"
METADATA = "169.254.169.254"


def _answers(*addresses: str):
    """A resolver giving one answer per lookup, the last one from then on."""
    answers = list(addresses)
    lookups: list[str] = []

    async def resolve(host: str, port: int) -> list:
        lookups.append(host)
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        return [(None, None, None, "", (address, port)) for address in answer.split(",")]

    resolve.lookups = lookups  # type: ignore[attr-defined]
    return resolve


@pytest.fixture
async def echo() -> AsyncIterator[int]:
    """A server that answers what it is sent, in upper case."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(1024):
            writer.write(data.upper())
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


async def _connect(gate: ConnectionGate, host: str, port: int, *, command: int = 1):
    reader, writer = await asyncio.open_connection("127.0.0.1", int(gate.server.rsplit(":", 1)[1]))
    writer.write(b"\x05\x01\x00")
    assert await reader.readexactly(2) == b"\x05\x00"
    try:
        packed = ipaddress.ip_address(host).packed
        target = bytes((1 if len(packed) == 4 else 4,)) + packed
    except ValueError:
        target = bytes((3, len(host))) + host.encode()
    writer.write(bytes((5, command, 0)) + target + struct.pack("!H", port))
    reply = await asyncio.wait_for(reader.readexactly(10), 5)
    return reply[1], reader, writer


async def _code(gate: ConnectionGate, host: str, port: int = 80, **kwargs) -> int:
    code, _reader, writer = await _connect(gate, host, port, **kwargs)
    writer.close()
    return code


def _loopback_admitted(host: str, address) -> str | None:
    return None if address.is_loopback else forbidden_address_reason(address)


async def test_the_bytes_go_both_ways_on_an_admitted_address(echo):
    gate = ConnectionGate(_loopback_admitted, resolve=_answers("127.0.0.1"))
    await gate.start()
    try:
        code, reader, writer = await _connect(gate, "site.example", echo)
        assert code == 0
        writer.write(b"hello")
        assert await asyncio.wait_for(reader.readexactly(5), 5) == b"HELLO"
        writer.close()
    finally:
        await gate.close()


async def test_each_connection_is_judged_on_the_address_it_would_open(echo):
    """The answer changes between two connections to one name: the second is refused, not sent."""
    resolve = _answers("127.0.0.1", METADATA)
    gate = ConnectionGate(_loopback_admitted, resolve=resolve)
    await gate.start()
    try:
        assert await _code(gate, "site.example", echo) == 0
        assert await _code(gate, "site.example", echo) == 2
        assert resolve.lookups == ["site.example", "site.example"], "one lookup per connection"
    finally:
        await gate.close()


async def test_one_refused_address_among_the_answers_refuses_the_connection(echo):
    gate = ConnectionGate(_loopback_admitted, resolve=_answers(f"127.0.0.1,{METADATA}"))
    await gate.start()
    try:
        assert await _code(gate, "site.example", echo) == 2
    finally:
        await gate.close()


async def test_a_host_that_does_not_resolve_is_unreachable():
    async def nowhere(host: str, port: int) -> list:
        raise OSError("no such name")

    gate = ConnectionGate(_loopback_admitted, resolve=nowhere)
    await gate.start()
    try:
        assert await _code(gate, "nowhere.example") == 4
    finally:
        await gate.close()


async def test_only_tcp_connections_are_served():
    gate = ConnectionGate(_loopback_admitted, resolve=_answers("127.0.0.1"))
    await gate.start()
    try:
        assert await _code(gate, "site.example", command=3) == 7
    finally:
        await gate.close()


@pytest.mark.parametrize("name", ["localhost", "app.localhost"])
async def test_localhost_names_are_loopback_as_in_a_browser(name, echo):
    gate = ConnectionGate(_loopback_admitted)
    await gate.start()
    try:
        assert await _code(gate, name, echo) == 0
    finally:
        await gate.close()


async def test_closing_the_gate_ends_the_connections_it_holds(echo):
    gate = ConnectionGate(_loopback_admitted, resolve=_answers("127.0.0.1"))
    await gate.start()
    _code, reader, _writer = await _connect(gate, "site.example", echo)
    await asyncio.wait_for(gate.close(), 5)
    assert await asyncio.wait_for(reader.read(), 5) == b""


async def test_an_outbound_proxy_of_the_environment_keeps_making_the_connections(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    assert await connection_gate.gate_for(_loopback_admitted) is None
    assert connection_gate.launch_options(None) == {}


async def test_the_browser_sends_loopback_names_to_the_gate_too(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    gate = await connection_gate.gate_for(_loopback_admitted)
    assert gate is not None
    try:
        assert connection_gate.launch_options(gate) == {"proxy": {"server": gate.server, "bypass": "<-loopback>"}}
    finally:
        await gate.close()


@pytest.mark.parametrize(
    ("host", "address", "declared", "admitted"),
    [
        ("app.example", PUBLIC, (), True),
        ("app.example", "10.0.0.5", (), False),
        # An application on a private network, declared by the profile, stays reachable.
        ("app.corp.example", "10.0.0.5", ("app.corp.example",), True),
        ("app.corp.example", "192.168.1.9", ("app.corp.example",), True),
        ("other.corp.example", "10.0.0.5", ("app.corp.example",), False),
        ("app.corp.example", METADATA, ("app.corp.example",), False),
        ("app.corp.example", "127.0.0.1", ("app.corp.example",), False),
    ],
)
def test_a_connection_follows_the_rule_of_the_profile(host, address, declared, admitted):
    refusal = browser.address_refusal(host, ipaddress.ip_address(address), TargetPolicy(frozenset(declared)))
    assert (refusal is None) is admitted
