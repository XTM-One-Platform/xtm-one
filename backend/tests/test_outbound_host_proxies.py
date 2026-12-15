"""``OUTBOUND_HOST_PROXIES``: chosen hosts reached through a proxy of their own.

Pins the setting's parse (a malformed entry refuses the boot), the mounts every
``egress_client`` and ``guarded_client_options`` client gets, that a relay route
still wins, that the operator-network URL check does not resolve a listed host
(the proxy does) while the public-only check still does, and, end to end, that
a guarded client sends a request for a name in no DNS to its proxy.
"""

from __future__ import annotations

import asyncio
import socket

import httpcore
import httpx
import pytest
from app.core import egress
from app.core.config import parse_host_proxies, settings
from app.services.web_fetch import (guarded_client_options,
                                    validate_outbound_url)

HOST = "api.internal.example"
PROXY = "http://proxy.internal.example:3128"


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "outbound_host_proxies", {HOST: PROXY})


# --- Parse -----------------------------------------------------------------


def test_parse_pairs_normalises_the_host() -> None:
    assert parse_host_proxies(f" API.Internal.Example = {PROXY} , other.example=https://p:8443", "X") == {
        HOST: PROXY,
        "other.example": "https://p:8443",
    }


def test_parse_empty_is_no_proxy() -> None:
    assert parse_host_proxies("", "X") == {}
    assert parse_host_proxies(None, "X") == {}


@pytest.mark.parametrize(
    "value",
    [
        HOST,  # no proxy
        f"{HOST}:443={PROXY}",  # a port in the host
        f"*.internal.example={PROXY}",  # a wildcard
        f"https://{HOST}={PROXY}",  # a scheme
        f"{HOST}=socks5://proxy:1080",  # not an http(s) proxy
        f"{HOST}=proxy.internal.example:3128",  # no scheme
    ],
)
def test_parse_refuses_a_malformed_entry(value: str) -> None:
    with pytest.raises(ValueError, match="OUTBOUND_HOST_PROXIES"):
        parse_host_proxies(value, "OUTBOUND_HOST_PROXIES")


def test_parse_error_never_shows_the_proxy_url() -> None:
    with pytest.raises(ValueError) as caught:
        parse_host_proxies(f"{HOST}=ftp://user:secret@proxy", "OUTBOUND_HOST_PROXIES")
    assert "secret" not in str(caught.value)


# --- Mounts ----------------------------------------------------------------


def _is_proxy(transport: object) -> bool:
    return isinstance(transport, httpx.AsyncHTTPTransport) and isinstance(transport._pool, httpcore.AsyncHTTPProxy)


def test_nothing_mounted_by_default() -> None:
    assert egress.host_proxy_mounts() == {}
    assert egress.host_proxy(HOST) is None


async def test_egress_client_sends_only_the_listed_host_through_its_proxy(listed: None) -> None:
    async with egress.egress_client() as client:
        assert _is_proxy(client._transport_for_url(httpx.URL(f"https://{HOST}/api/")))
        assert _is_proxy(client._transport_for_url(httpx.URL(f"http://{HOST.upper()}:8080/")))
        assert not _is_proxy(client._transport_for_url(httpx.URL("https://other.example/")))


async def test_the_listed_host_wins_over_the_environment_proxy(listed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://corporate-proxy.example:8080")
    async with egress.egress_client() as client:
        transport = client._transport_for_url(httpx.URL(f"https://{HOST}/"))
        assert _is_proxy(transport)
        assert transport._pool._proxy_url.host == b"proxy.internal.example"


async def test_a_relay_route_wins_over_the_host_proxy(listed: None) -> None:
    relayed = httpx.MockTransport(lambda request: httpx.Response(204))

    class Route:
        def transport(self) -> httpx.AsyncBaseTransport:
            return relayed

    async with egress.egress_client() as client:
        with egress.egress_route(Route()):  # type: ignore[arg-type]
            assert client._transport_for_url(httpx.URL(f"https://{HOST}/")) is relayed


async def test_guarded_client_options_mount_the_host_with_their_verify(listed: None) -> None:
    options = guarded_client_options(allow_private=True)
    assert _is_proxy(options["mounts"][f"all://{HOST}"])  # type: ignore[index]
    async with egress.egress_client(**options) as client:
        assert _is_proxy(client._transport_for_url(httpx.URL(f"https://{HOST}/")))
        assert not _is_proxy(client._transport_for_url(httpx.URL("https://other.example/")))


def test_guarded_client_options_unchanged_without_the_setting() -> None:
    assert "mounts" not in guarded_client_options(allow_private=True)


# --- URL check ---------------------------------------------------------------


def _no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> list:
        raise socket.gaierror("no such name")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def test_operator_policy_does_not_resolve_a_listed_host(listed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_dns(monkeypatch)
    url = f"https://{HOST}/oauth2/token/"
    assert validate_outbound_url(url, allow_private=True) == url


def test_public_only_policy_still_resolves_a_listed_host(listed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_dns(monkeypatch)
    with pytest.raises(ValueError):
        validate_outbound_url(f"https://{HOST}/", allow_private=False)


def test_a_listed_host_with_credentials_is_refused(listed: None) -> None:
    with pytest.raises(ValueError, match="credentials"):
        validate_outbound_url(f"https://user:pass@{HOST}/", allow_private=True)


def test_an_unlisted_unresolvable_host_is_still_refused(listed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_dns(monkeypatch)
    with pytest.raises(ValueError):
        validate_outbound_url("https://unlisted.internal.example/", allow_private=True)


# --- End to end ----------------------------------------------------------------


async def test_a_guarded_client_reaches_a_name_in_no_dns_through_its_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forward proxy on loopback answers for a ``.invalid`` name no resolver knows."""
    seen: list[bytes] = []

    async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await reader.readline())
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 13\r\nConnection: close\r\n\r\nvia the proxy")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(settings, "outbound_host_proxies", {"saas.invalid": f"http://127.0.0.1:{port}"})
    async with server:
        url = "http://saas.invalid/api/instance/"
        validate_outbound_url(url, allow_private=True)
        async with egress.egress_client(**guarded_client_options(allow_private=True)) as client:
            response = await client.get(url)
    assert response.text == "via the proxy"
    assert seen == [b"GET http://saas.invalid/api/instance/ HTTP/1.1\r\n"]
