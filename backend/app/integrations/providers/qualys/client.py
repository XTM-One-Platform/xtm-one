# SPDX-License-Identifier: Apache-2.0

"""The Qualys API: its paths, its XML answers and its ``id_min`` pages, for every reader of it (#7208).

The agent tools, the inventory source and the findings reader share the lists; what each asks (parameters, pages at
most) and what it says of a failure stay its own.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

from app.integrations.http import safe_request
from app.services.ctem.sources.scanner_findings import CutReadError

LABEL = "Qualys"
HOSTS = "/api/2.0/fo/asset/host/"
DETECTIONS = "/api/2.0/fo/asset/host/vm/detection/"
KNOWLEDGE_BASE = "/api/2.0/fo/knowledge_base/vuln/"

_ID_MIN = re.compile(r"[?&]id_min=(\d+)")

#: One parsed page of hosts: the hosts, the ``id_min`` of the next page (``""`` on the last), an error.
HostPage = tuple[list[dict[str, Any]], str, str]


def parse_xml(content: str) -> Any | None:
    """The root of an answer, ``None`` when it is unparseable or refused (entities)."""
    import defusedxml.ElementTree as DefusedET  # type: ignore[import-untyped]

    try:
        return DefusedET.fromstring(content)
    except Exception:  # unparseable or refused (entities): no page
        return None


def text_of(elem: Any, path: str) -> str:
    """The text of *path* under *elem*, ``""`` when absent."""
    child = elem.find(path) if elem is not None else None
    return str(child.text or "").strip() if child is not None else ""


def next_id_min(root: Any) -> str | None:
    """The ``id_min`` of the page after *root*, ``""`` on the last one, ``None`` when it names one with no id."""
    url = text_of(root.find(".//WARNING"), "URL")
    match = _ID_MIN.search(url)
    if url and not match:
        return None
    return match.group(1) if match else ""


async def each_page(
    http: Any,
    api: str,
    headers: Mapping[str, str],
    path: str,
    *,
    action: str,
    params: Mapping[str, Any],
    read_page: Callable[[str], HostPage],
    max_pages: int,
    unread: str,
    cut: str,
    refused: Callable[[int], str] | None = None,
) -> AsyncIterator[list[dict[str, Any]]]:
    """The hosts of each page of *path*, as *read_page* parses them, to the last page.

    :class:`CutReadError` on a failed or unreadable page (*unread* when nothing says why, *refused* of the status when
    the API refuses the credential) and past *max_pages* (*cut*).
    """
    id_min = ""
    expected: dict[str, Any] = {} if refused is None else {"expected_statuses": {401, 403}}
    for _page in range(max_pages):
        resp, err = await safe_request(
            http,
            "get",
            f"{api}{path}",
            LABEL,
            action,
            headers=headers,
            params={**params, **({"id_min": id_min} if id_min else {})},
            **expected,
        )
        if refused is not None and resp is not None and resp.status_code in (401, 403):
            raise CutReadError(refused(resp.status_code))
        if err or resp is None:
            raise CutReadError(err or unread)
        hosts, id_min, error = read_page(resp.text)
        if error:
            raise CutReadError(error)
        yield hosts
        if not id_min:
            return
    raise CutReadError(cut)
