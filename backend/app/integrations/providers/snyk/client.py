# SPDX-License-Identifier: Apache-2.0

"""The Snyk client: the host, the headers, one GET and the paging, for the agent tools, the inventory and the signals.

A caller keeps what is its own: how many pages it reads, and what it says of a refused or cut read.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.integrations.http import TRANSIENT_RETRY_STATUSES, parse_compound_token, safe_request

DEFAULT_BASE_URL = "https://api.snyk.io"
#: The REST API version every call pins (Snyk dates its REST versions).
REST_VERSION = "2024-10-15"


def snyk_base_url(base_url: str) -> str:
    """The API host with no path: empty gives ``https://api.snyk.io``; ``api.eu.snyk.io/rest`` gives ``https://api.eu.snyk.io``.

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


def split_token(token: str) -> tuple[str, str]:
    """The API host and the API token of the compound ``base_url||api_token`` (the base URL may be left out)."""
    base_url, api_token = "", token or ""
    if "||" in api_token:
        base_url, api_token = parse_compound_token(api_token, 2, greedy_last=True)
    return snyk_base_url(base_url or ""), (api_token or "").strip()


def build_snyk_headers(api_token: str, *, json_api: bool = False) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    media = "application/vnd.api+json" if json_api else "application/json"
    return {"Authorization": f"token {api_token}", "Accept": media, "Content-Type": media}


def next_cursor(data: Any) -> str:
    """The ``starting_after`` cursor of the ``links.next`` of a REST list response, or ``""``."""
    links = data.get("links") if isinstance(data, dict) else None
    nxt = links.get("next") if isinstance(links, dict) else None
    if isinstance(nxt, dict):
        nxt = nxt.get("href")
    if not isinstance(nxt, str) or not nxt:
        return ""
    values = parse_qs(urlparse(nxt).query).get("starting_after") or [""]
    return values[0]


def orgs_url(host: str) -> str:
    """The organizations the token reaches."""
    return f"{host}/rest/orgs"


def projects_url(host: str, org_id: str) -> str:
    """The projects of one organization."""
    return f"{orgs_url(host)}/{org_id}/projects"


def issues_url(host: str, org_id: str) -> str:
    """The issues of one organization."""
    return f"{orgs_url(host)}/{org_id}/issues"


def sbom_url(host: str, org_id: str, project_id: str) -> str:
    """The SBOM of one project."""
    return f"{projects_url(host, org_id)}/{project_id}/sbom"


async def get(
    client: httpx.AsyncClient,
    api_token: str,
    url: str,
    action: str,
    params: Mapping[str, Any],
    *,
    json_api: bool = True,
    expected_statuses: set[int] | None = None,
) -> tuple[httpx.Response | None, str | None]:
    """One GET, a transient 5xx retried: ``(response, error)``. A REST call (*json_api*) pins the API version."""
    return await safe_request(
        client,
        "get",
        url,
        "Snyk",
        action,
        headers=build_snyk_headers(api_token, json_api=json_api),
        params={**params, "version": REST_VERSION} if json_api else dict(params),
        retry_statuses=TRANSIENT_RETRY_STATUSES,
        **({"expected_statuses": expected_statuses} if expected_statuses else {}),
    )


class UnreadError(Exception):
    """A page that was not read: the error, and the status when Snyk answered one the caller expected."""

    def __init__(self, error: str | None, status: int | None = None) -> None:
        super().__init__(error or "")
        self.error = error
        self.status = status


async def read_json(
    client: httpx.AsyncClient,
    api_token: str,
    url: str,
    action: str,
    params: Mapping[str, Any],
    *,
    refusals: bool = False,
) -> Any:
    """The body of one REST read, else :class:`UnreadError`; *refusals*: a 401 or 403 is raised with its status."""
    expected = {401, 403} if refusals else None
    resp, err = await get(client, api_token, url, action, params, expected_statuses=expected)
    if refusals and resp is not None and resp.status_code in (401, 403):
        raise UnreadError(err, resp.status_code)
    if err or resp is None:
        raise UnreadError(err)
    return resp.json()


async def read_all(
    client: httpx.AsyncClient,
    api_token: str,
    url: str,
    action: str,
    params: Mapping[str, Any],
    *,
    page_size: int,
    max_pages: int,
    refusals: bool = False,
) -> tuple[list[Mapping[str, Any]], bool]:
    """Every row of a REST list, and whether it was cut at *max_pages*; :class:`UnreadError` on a page not read."""
    rows: list[Mapping[str, Any]] = []
    query = {**params, "limit": page_size}
    for _page in range(max_pages):
        body = await read_json(client, api_token, url, action, query, refusals=refusals)
        data = body.get("data") if isinstance(body, Mapping) else None
        rows.extend(r for r in (data if isinstance(data, list) else []) if isinstance(r, Mapping))
        cursor = next_cursor(body)
        if not cursor:
            return rows, False
        query = {**query, "starting_after": cursor}
    return rows, True
