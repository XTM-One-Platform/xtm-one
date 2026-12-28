# SPDX-License-Identifier: Apache-2.0

"""The OpenAEV assets a CTEM case asks for by host, read through the caller's reader."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.integrations.providers.openaev._common import _multi_contains_filter, _search_body

#: ``(integration_id, method, path, json) -> body | None``: one OpenAEV read (injected in tests).
Reader = Callable[[str, str, str, Any], Awaitable[Any]]


async def assets_of_host(reader: Reader, integration_id: str, host: str) -> list[str]:
    """The OpenAEV assets whose hostname, name or address is *host*."""
    body = _search_body(
        size=10, filter_group=_multi_contains_filter(["asset_name", "asset_hostname", "asset_ips"], host)
    )
    found = await reader(integration_id, "post", "/api/endpoints/search", body)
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
