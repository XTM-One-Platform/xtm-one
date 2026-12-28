# SPDX-License-Identifier: Apache-2.0

"""The runZero client: the console URL, the headers, the exports and one call, for the agent tools and the inventory."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

import httpx

from app.integrations.http import TRANSIENT_RETRY_STATUSES, parse_compound_token, safe_request

PROVIDER = "runZero"
DEFAULT_BASE_URL = "https://console.runzero.com"
API_PATH = "/api/v1.0"

#: The organization exports: every row of the inventory in one answer, no paging.
ASSETS_EXPORT = "/export/org/assets.json"
SOFTWARE_EXPORT = "/export/org/software.json"
VULNERABILITIES_EXPORT = "/export/org/vulnerabilities.json"


def runzero_base_url(base_url: str) -> str:
    """The console host with no path: empty gives ``https://console.runzero.com``.

    Shared by the tools and the connectivity test. An ``http://`` URL keeps its
    scheme so the call fails visibly instead of being upgraded silently.
    """
    raw = (base_url or "").strip()
    if not raw:
        return DEFAULT_BASE_URL
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if not parsed.netloc:
        return DEFAULT_BASE_URL
    return f"{parsed.scheme}://{parsed.netloc}"


def api_root(base_url: str) -> str:
    """The root every API path is under."""
    return f"{runzero_base_url(base_url)}{API_PATH}"


def split_token(token: str) -> tuple[str, str]:
    """The console URL (empty: the cloud console) and the API token of ``base_url||api_token``."""
    base_url, api_token = "", token or ""
    if "||" in api_token:
        base_url, api_token = parse_compound_token(api_token, 2, greedy_last=True)
    return (base_url or "").strip(), (api_token or "").strip()


def build_runzero_headers(api_token: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    return {
        "Authorization": f"Bearer {api_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


async def call(
    client: httpx.AsyncClient,
    api: str,
    api_token: str,
    method: str,
    path: str,
    action: str,
    *,
    params: Mapping[str, Any] | None = None,
    body: Any = None,
    retry: bool = False,
    refusals: bool = False,
) -> tuple[httpx.Response | None, str | None]:
    """One API call: ``(response, error)``.

    *retry*: a transient 5xx is retried, for a read alone (a write may have landed). *refusals*: a 401 or 403 is
    answered as a response, for the caller to word.
    """
    kwargs: dict[str, Any] = {"headers": build_runzero_headers(api_token)}
    if params is not None:
        kwargs["params"] = dict(params)
    if body is not None:
        kwargs["json"] = body
    if retry:
        kwargs["retry_statuses"] = TRANSIENT_RETRY_STATUSES
    if refusals:
        kwargs["expected_statuses"] = {401, 403}
    return await safe_request(client, method, f"{api}{path}", PROVIDER, action, **kwargs)
