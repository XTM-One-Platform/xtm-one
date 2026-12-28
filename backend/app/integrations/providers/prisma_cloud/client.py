# SPDX-License-Identifier: Apache-2.0

"""The Prisma Cloud client: the API host, the headers and the login, for the agent tools, the inventory and the signals."""

from __future__ import annotations

from urllib.parse import urlparse

import httpx

from app.core.egress import egress_client
from app.core.failures import failure
from app.core.utils import format_exception_message

DEFAULT_API_URL = "https://api.prismacloud.io"


def prisma_api_url(api_url: str) -> str:
    """The API host of the tenant's stack, no path: empty gives ``https://api.prismacloud.io``.

    The console URL (``app.prismacloud.io``, ``app2.eu.prismacloud.io``) is
    mapped to its API host (``api...``), the one the login answers on. Shared
    by the tools and the connectivity test. An ``http://`` URL keeps its scheme
    so the call fails visibly instead of being upgraded silently.
    """
    raw = (api_url or "").strip()
    if not raw:
        return DEFAULT_API_URL
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    host = parsed.netloc
    if not host:
        return DEFAULT_API_URL
    if host.startswith("app.") or (host.startswith("app") and ".prismacloud." in host):
        host = "api" + host[len("app") :]
    return f"{parsed.scheme}://{host}"


def build_prisma_headers(jwt: str = "") -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if jwt:
        headers["x-redlock-auth"] = jwt
    return headers


async def request_prisma_token(api_url: str, access_key_id: str, secret_key: str) -> tuple[str | None, str]:
    """Exchange the access key for a JWT on ``POST /login``: ``(token, error)``.

    The login takes no prior authentication; its body never reaches a log.
    """
    if not (access_key_id and secret_key):
        return None, "missing access key ID or secret key"
    try:
        async with egress_client(timeout=20) as client:
            resp = await client.post(
                f"{prisma_api_url(api_url)}/login",
                json={"username": access_key_id, "password": secret_key},
                headers=build_prisma_headers(),
            )
    except httpx.HTTPError as exc:
        return None, failure(f"unreachable ({format_exception_message(exc)})", exc)
    if resp.status_code in (401, 403):
        return None, f"HTTP {resp.status_code}: the access key was refused"
    if not resp.is_success:
        return None, failure(f"HTTP {resp.status_code}", resp.status_code)
    try:
        body = resp.json()
    except ValueError:
        return None, "the login answered a non-JSON body (check the API URL: api.*, not app.*)"
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token:
        return None, "the login answered no token"
    return token, ""
