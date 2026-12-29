# SPDX-License-Identifier: Apache-2.0

"""The SentinelOne management API: its paths and its cursor pages, for every reader of it (#7208).

The agent tools, the inventory source and the findings reader share the lists; what each asks (filters, page size,
pages at most) stays its own.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

from app.integrations.http import safe_request
from app.services.ctem.sources.scanner_findings import CutReadError, mapping

LABEL = "SentinelOne"
API = "/web/api/v2.1"
AGENTS = "/agents"
APPLICATIONS = "/installed-applications"
APPLICATION_CVES = "/installed-applications/cves"
SITES = "/sites"
GROUPS = "/groups"


def read_headers(api_token: str) -> dict[str, str]:
    """The headers of a read with *api_token*."""
    return {"Authorization": f"ApiToken {api_token}", "Accept": "application/json"}


async def each_page(
    http: Any,
    api: str,
    headers: Mapping[str, str],
    path: str,
    what: str,
    *,
    params: Mapping[str, Any],
    max_pages: int,
    refused: Callable[[int], str] | None = None,
    nested: str = "",
    cursor_of: Callable[[Any], str] = lambda cursor: str(cursor or ""),
) -> AsyncIterator[tuple[Mapping[str, Any], list[Mapping[str, Any]]]]:
    """Each page of *path* (its envelope and its rows) until its cursor ends.

    ``/sites`` answers its rows one level deeper, under *nested*. :class:`CutReadError` on a failed page (*refused* of
    the status when the API refuses the credential), on an answer that holds an error, and past *max_pages*.
    """
    cursor = ""
    expected: dict[str, Any] = {} if refused is None else {"expected_statuses": {401, 403}}
    for _page in range(max_pages):
        resp, err = await safe_request(
            http,
            "get",
            f"{api}{path}",
            LABEL,
            what,
            headers=headers,
            params={**params, **({"cursor": cursor} if cursor else {})},
            **expected,
        )
        if refused is not None and resp is not None and resp.status_code in (401, 403):
            raise CutReadError(refused(resp.status_code))
        if err or resp is None:
            raise CutReadError(err or f"{LABEL}: {what} unread")
        body = mapping(resp.json())
        if body.get("errors"):
            raise CutReadError(f"{LABEL}: {what} answered an error")
        data = body.get("data")
        if nested and isinstance(data, Mapping):
            data = data.get(nested)
        rows = [r for r in (data if isinstance(data, list) else []) if isinstance(r, Mapping)]
        yield body, rows
        cursor = cursor_of(mapping(body.get("pagination")).get("nextCursor"))
        if not cursor or not rows:
            return
    raise CutReadError(f"{LABEL}: {what} cut at {max_pages} pages")
