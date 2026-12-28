# SPDX-License-Identifier: Apache-2.0

"""The InsightVM API of Rapid7: its paths and its cursor pages, for every reader of it (#7208).

The agent tools, the inventory source and the findings reader ask the same two lists; what each asks (page size,
filter, pages at most) and what it says of a failure stay its own.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

from app.integrations.http import safe_request
from app.services.ctem.sources.scanner_findings import CutReadError

LABEL = "Rapid7"
ASSETS = "/vm/v4/integration/assets"
VULNERABILITIES = "/vm/v4/integration/vulnerabilities"


async def each_page(
    http: Any,
    api: str,
    headers: Mapping[str, str],
    path: str,
    *,
    action: str,
    params: Mapping[str, Any],
    body: Mapping[str, Any],
    max_pages: int,
    unread: str,
    cut: str,
    refused: Callable[[int], str] | None = None,
    cursor_of: Callable[[Any], str] = lambda cursor: str(cursor or "").strip(),
) -> AsyncIterator[tuple[Any, list[Mapping[str, Any]]]]:
    """Each page of *path* (its answer, and the rows of its ``data``) until its cursor ends.

    :class:`CutReadError` on a failed page (*unread* when nothing says why, *refused* of the status when the API
    refuses the credential) and past *max_pages* (*cut*).
    """
    cursor = ""
    expected: dict[str, Any] = {} if refused is None else {"expected_statuses": {401, 403}}
    for _page in range(max_pages):
        resp, err = await safe_request(
            http,
            "post",
            f"{api}{path}",
            LABEL,
            action,
            headers=headers,
            params={**params, **({"cursor": cursor} if cursor else {})},
            json=body,
            **expected,
        )
        if refused is not None and resp is not None and resp.status_code in (401, 403):
            raise CutReadError(refused(resp.status_code))
        if err or resp is None:
            raise CutReadError(err or unread)
        answer = resp.json() or {}
        data = answer.get("data") if isinstance(answer, Mapping) else None
        rows = [r for r in (data if isinstance(data, list) else []) if isinstance(r, Mapping)]
        yield answer, rows
        metadata = answer.get("metadata") if isinstance(answer, Mapping) else None
        cursor = cursor_of(metadata.get("cursor")) if isinstance(metadata, Mapping) else ""
        if not cursor or not rows:
            return
    raise CutReadError(cut)
