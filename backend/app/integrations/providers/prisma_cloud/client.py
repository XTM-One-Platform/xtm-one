# SPDX-License-Identifier: Apache-2.0

"""The Prisma Cloud client: the login, one call and the paging, for the agent tools, the inventory and the signals.

A caller keeps what is its own: its filters and page size, how many pages it reads, and what it says of a refused
or cut read.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.egress import egress_client
from app.core.failures import failure
from app.core.utils import format_exception_message
from app.integrations.http import TRANSIENT_RETRY_STATUSES, parse_compound_token, safe_request

PROVIDER = "Prisma Cloud"
DEFAULT_API_URL = "https://api.prismacloud.io"

#: The names of the cloud accounts the key reaches.
ACCOUNTS = "/cloud/name"
#: The policy alerts: a GET with its filters in the query, a POST with them in the body.
ALERTS = "/v2/alert"
#: The Asset Explorer: every resource, scanned or not.
RESOURCES = "/v2/resource/scan_info"
#: The issues of the Code Security periodic scan.
CODE_ISSUES = "/code/api/v2/code-issues/branch_scan"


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


def split_token(token: str) -> tuple[str, str, str]:
    """The parts of the compound ``api_url||access_key_id||secret_key``, the URL as it was entered."""
    api_url, access_key_id, secret_key = parse_compound_token(token or "", 3, greedy_last=True)
    return api_url.strip(), access_key_id.strip(), secret_key.strip()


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


async def call(
    client: httpx.AsyncClient,
    api: str,
    jwt: str,
    method: str,
    path: str,
    action: str,
    *,
    params: Mapping[str, Any] | None = None,
    body: Any = None,
    read: bool = True,
    refusals: bool = False,
) -> tuple[httpx.Response | None, str | None]:
    """One API call: ``(response, error)``.

    A *read* (a GET, or a POST that only searches) retries a transient 5xx; a write never does, the change may have
    landed. *refusals*: a 401 or 403 is answered as a response, for the caller to word.
    """
    kwargs: dict[str, Any] = {"headers": build_prisma_headers(jwt)}
    if params is not None:
        kwargs["params"] = dict(params)
    if body is not None:
        kwargs["json"] = body
    if read:
        kwargs["retry_statuses"] = TRANSIENT_RETRY_STATUSES
    if refusals:
        kwargs["expected_statuses"] = {401, 403}
    return await safe_request(client, method, f"{api}{path}", PROVIDER, action, **kwargs)


class UnreadError(Exception):
    """A page that was not read: the error, and the status when Prisma Cloud answered a refusal the caller words."""

    def __init__(self, error: str | None, status: int | None = None) -> None:
        super().__init__(error or "")
        self.error = error
        self.status = status


class CutReadError(Exception):
    """A list with more pages than the caller reads."""


async def pages(
    client: httpx.AsyncClient,
    api: str,
    jwt: str,
    method: str,
    path: str,
    action: str,
    query: Callable[[str], Mapping[str, Any]],
    *,
    max_pages: int,
    refusals: bool = False,
) -> AsyncIterator[Mapping[str, Any]]:
    """Each page of a list walked by its ``nextPageToken``.

    *query* gives what the page of a token (``""``: the first) is asked with, the query of a GET and the body of a
    POST. :class:`UnreadError` on a page not read, :class:`CutReadError` past *max_pages*.
    """
    page_token = ""
    for _page in range(max_pages):
        asked = query(page_token)
        sent: dict[str, Any] = {"params": asked} if method == "get" else {"body": asked}
        resp, err = await call(client, api, jwt, method, path, action, refusals=refusals, **sent)
        if refusals and resp is not None and resp.status_code in (401, 403):
            raise UnreadError(err, resp.status_code)
        if err or resp is None:
            raise UnreadError(err)
        answer = resp.json()
        page: Mapping[str, Any] = answer if isinstance(answer, Mapping) else {}
        yield page
        page_token = str(page.get("nextPageToken") or "").strip()
        if not page_token:
            return
    raise CutReadError
