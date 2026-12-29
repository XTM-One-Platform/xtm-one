# SPDX-License-Identifier: Apache-2.0

"""The Okta client: the org URL, the headers, one GET and its cursor, for the agent tools, the inventory and the signals."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.integrations.http import TRANSIENT_RETRY_STATUSES, safe_request

API_PREFIX = "/api/v1"
#: The System Log.
LOGS = "/logs"

_LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def okta_org_url(base_url: str) -> str:
    """The org URL with no path: ``acme.okta.com`` and ``https://acme.okta.com/api/v1`` give ``https://acme.okta.com``.

    Shared by the tools and the connectivity test. An ``http://`` URL keeps its
    scheme so the call fails visibly instead of being upgraded silently.
    """
    raw = (base_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def build_okta_headers(api_token: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    return {
        "Authorization": f"SSWS {api_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def next_cursor(link_header: str | None) -> str:
    """The ``after`` cursor of the ``rel="next"`` link of an Okta list response, or ``""``."""
    match = _LINK_NEXT.search(link_header or "")
    if not match:
        return ""
    values = parse_qs(urlparse(match.group(1)).query).get("after") or [""]
    return values[0]


async def get(
    client: httpx.AsyncClient, org_url: str, api_token: str, path: str, action: str, params: Mapping[str, Any]
) -> tuple[httpx.Response | None, str | None]:
    """One GET of the management API, a transient 5xx retried: ``(response, error)``."""
    return await safe_request(
        client,
        "get",
        f"{org_url}{API_PREFIX}{path}",
        "Okta",
        action,
        headers=build_okta_headers(api_token),
        params=dict(params),
        retry_statuses=TRANSIENT_RETRY_STATUSES,
    )
