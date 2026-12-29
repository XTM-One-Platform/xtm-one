# SPDX-License-Identifier: Apache-2.0

"""The OpenAEV assets a CTEM case asks for by host, read through the caller's reader."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.integrations.providers.openaev import paths
from app.integrations.providers.openaev._common import _multi_contains_filter, _search_body

#: ``(integration_id, method, path, json) -> body | None``: one OpenAEV read (injected in tests).
Reader = Callable[[str, str, str, Any], Awaitable[Any]]


async def assets_of_host(reader: Reader, integration_id: str, host: str) -> list[str]:
    """The OpenAEV assets whose hostname, name or address is *host*."""
    body = _search_body(
        size=10, filter_group=_multi_contains_filter(["asset_name", "asset_hostname", "asset_ips"], host)
    )
    found = await reader(integration_id, "post", paths.ENDPOINTS_SEARCH, body)
    content = found.get("content", []) if isinstance(found, Mapping) else found
    wanted = host.lower()
    return [
        str(a.get("asset_id"))
        for a in (content if isinstance(content, list) else [])
        if isinstance(a, Mapping)
        and a.get("asset_id")
        and (
            str(a.get("asset_hostname") or "").lower() == wanted
            or str(a.get("asset_name") or "").lower() == wanted
            or wanted in [str(ip).lower() for ip in a.get("asset_ips") or []]
        )
    ]


async def asset_injects(reader: Reader, integration_id: str, asset_ref: str, *, size: int) -> Any:
    """The first *size* injects played on an asset; *asset_ref* is its id as the path takes it."""
    return await reader(
        integration_id, "post", f"/api/assets/{asset_ref}/injects/search", _search_body(page=0, size=size)
    )


async def pages(
    reader: Reader,
    integration_id: str,
    path: str,
    filters: dict[str, Any] | None = None,
    *,
    size: int,
    most: int,
    gone: Any,
) -> Any:
    """The rows of an OpenAEV search, *most* pages at most; *gone* (the reader's not found answer) or ``None`` unread."""
    rows: list[dict[str, Any]] = []
    for page in range(most):
        body = await reader(integration_id, "post", path, _search_body(page=page, size=size, filter_group=filters))
        if body is gone:
            return gone
        if not isinstance(body, dict):
            return None
        content = body.get("content")
        rows += [r for r in content if isinstance(r, dict)] if isinstance(content, list) else []
        if body.get("last") is not False:
            break
    return rows
