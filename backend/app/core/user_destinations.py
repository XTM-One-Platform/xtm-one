# SPDX-License-Identifier: Apache-2.0

"""Where the platform goes for a URL a person or an agent gave it.

One rule for the features whose job includes an organization's internal sites:
a cloud metadata address is never connected to, and every other address is,
unless ``USER_URLS_PUBLIC_ONLY`` keeps them to public addresses.

:func:`guarded_client` applies it to each connection, a redirect's included, on
the address connected to (:mod:`app.core.pinned_transport`). Behind an outbound
proxy (``HTTP_PROXY`` / ``HTTPS_PROXY`` with ``NO_PROXY`` applied, or
``OUTBOUND_HOST_PROXIES``) the proxy resolves and connects: the request still
goes through it, once the address its URL spells or resolves to from here is
checked. A name only the proxy can resolve is left to the proxy.

A request routed through a relay group goes to the relay, which checks its own
allow-list.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from typing import Any

import httpx

from app.core import config
from app.core.destination_policy import (
    IPAddress,
    forbidden_address_reason,
    is_metadata_address,
    shorthand_ipv4_address,
)
from app.core.egress import egress_client
from app.core.pinned_transport import PinnedTransport, PolicyRefusal, system_resolve

logger = logging.getLogger(__name__)

#: What a refused connection answers, whatever the reason: the host, the
#: address and its class go to the log only.
REFUSED_DETAIL = "This URL is not allowed: the platform does not connect to that address."

# A lookup made only to check a request a proxy carries, so a network whose
# names the proxy alone resolves waits this long at most.
_PROXY_CHECK_DNS_TIMEOUT_SECONDS = 5.0


def address_refusal(ip: IPAddress) -> str | None:
    """Why a URL a person or an agent gave may not lead to *ip*, or ``None``."""
    if is_metadata_address(ip):
        return "cloud metadata endpoint"
    if config.settings.user_urls_public_only:
        return forbidden_address_reason(ip)
    return None


async def _resolve(host: str, port: int) -> list[Any]:
    """The system's resolver: one seam, so a test can stand in for DNS."""
    return await system_resolve(host, port)


def _parse_ip(address: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return None


async def _addresses_seen_from_here(url: httpx.URL) -> list[IPAddress]:
    """The address *url*'s host is or spells, else those it resolves to; none when it does not resolve."""
    host = url.raw_host.decode("ascii")
    spelled = _parse_ip(url.host) or _parse_ip(shorthand_ipv4_address(host) or "")
    if spelled is not None:
        return [spelled]
    port = url.port or (80 if url.scheme == "http" else 443)
    try:
        infos = await asyncio.wait_for(_resolve(host, port), _PROXY_CHECK_DNS_TIMEOUT_SECONDS)
    except (OSError, TimeoutError, UnicodeError):
        return []
    return [ip for info in infos if (ip := _parse_ip(str(info[4][0]))) is not None]


class _CheckedProxyTransport(httpx.AsyncHTTPTransport):
    """Sends a request through an outbound proxy once its destination is checked."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        for ip in await _addresses_seen_from_here(request.url):
            if why := address_refusal(ip):
                logger.warning(
                    "Refused to send a request for %r through the outbound proxy: %s, a %s",
                    request.url.host[:200],
                    ip,
                    why,
                )
                raise httpx.ConnectError(REFUSED_DETAIL, request=request) from PolicyRefusal(REFUSED_DETAIL)
        return await super().handle_async_request(request)


def _proxy_mounts() -> dict[str, httpx.AsyncBaseTransport | None]:
    """The proxies httpx reads from the environment, and those of ``OUTBOUND_HOST_PROXIES``.

    httpx's own reading, so a request goes through the proxy it would go
    through without the check; ``None`` is a host ``NO_PROXY`` exempts, which
    the client then connects to itself.
    """
    from httpx._utils import get_environment_proxies

    proxies = get_environment_proxies()
    proxies.update({f"all://{host}": proxy for host, proxy in config.settings.outbound_host_proxies.items()})
    return {
        pattern: None if proxy is None else _CheckedProxyTransport(proxy=proxy) for pattern, proxy in proxies.items()
    }


def guarded_client(**kwargs: Any) -> httpx.AsyncClient:
    """``egress_client(**kwargs)`` whose requests are held to :func:`address_refusal`.

    A refused request raises ``httpx.ConnectError`` with :data:`REFUSED_DETAIL`
    (:func:`app.core.pinned_transport.is_policy_refusal` recognises it).
    """
    transport = PinnedTransport(
        lambda _url, ip: address_refusal(ip),
        refusal=REFUSED_DETAIL,
        resolve=lambda host, port: _resolve(host, port),
    )
    return egress_client(transport=transport, mounts=_proxy_mounts(), trust_env=False, **kwargs)
