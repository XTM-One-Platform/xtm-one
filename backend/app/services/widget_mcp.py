# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""MCP servers an agent's public web widget may call.

Anonymous visitors drive whatever the widget calls, so a server qualifies only
when it sends no credential and reaches only the public internet: a remote
transport, no stored header, no OAuth, no relay, no secret in its URL, and a
host that resolves to global addresses. Checked on save and on every turn.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import redact_secret_text
from app.models.mcp_server import MCPServer
from app.tools import mcp_destinations
from app.tools.mcp_destinations import MCPServerURLRefusedError

REMOTE_TRANSPORTS = frozenset({"sse", "streamable_http"})
_DNS_TIMEOUT_SECONDS = 3.0


def _host_may_be_public(url: str) -> bool:
    """No lookup: refuse a host that names this machine or the local network."""
    try:
        parsed = mcp_destinations.parse_server_url(url)
    except MCPServerURLRefusedError:
        return False
    host = parsed.host.lower().rstrip(".")
    spelled = mcp_destinations._spelled_address(parsed)
    if spelled is not None:
        return spelled.is_global
    return "." in host and not host.endswith(".localhost")


def public_widget_eligible(srv: Any) -> bool:
    """Whether *srv* may be offered to anonymous visitors of a widget (no DNS lookup)."""
    url = getattr(srv, "url", None)
    return (
        getattr(srv, "transport", None) in REMOTE_TRANSPORTS
        and getattr(srv, "auth_mode", None) != "oauth"
        and not getattr(srv, "headers_enc", None)
        and not getattr(srv, "relay_group_id", None)
        and isinstance(url, str)
        and redact_secret_text(url) == url
        and _host_may_be_public(url)
    )


async def resolves_publicly(url: str) -> bool:
    """Every address the host resolves to is global; an unresolvable host is not."""
    parsed = mcp_destinations.parse_server_url(url)
    if mcp_destinations._spelled_address(parsed) is not None:
        return _host_may_be_public(url)
    port = parsed.port or mcp_destinations._DEFAULT_PORTS[parsed.scheme]
    try:
        infos = await asyncio.wait_for(
            mcp_destinations._resolve(parsed.raw_host.decode("ascii"), port), _DNS_TIMEOUT_SECONDS
        )
    except (OSError, TimeoutError, UnicodeError):
        return False
    addresses = [mcp_destinations._parse_ip(str(info[4][0])) for info in infos]
    return bool(addresses) and all(ip is not None and ip.is_global for ip in addresses)


async def usable_on_widget(srv: Any) -> bool:
    """:func:`public_widget_eligible`, plus the DNS check."""
    return public_widget_eligible(srv) and await resolves_publicly(srv.url)


def widget_mcp_server_ids(agent: Any) -> list[str]:
    """The servers the owner allowed on the widget that the agent still uses."""
    bound = {str(i) for i in getattr(agent, "mcp_server_ids", None) or []}
    return [str(i) for i in getattr(agent, "web_mcp_server_ids", None) or [] if str(i) in bound]


async def validate_web_mcp_server_ids(
    db: AsyncSession,
    requested: Iterable[str],
    *,
    bound_ids: Iterable[str] | None,
    stored_ids: Iterable[str] | None = None,
) -> list[str]:
    """*requested*, de-duplicated, or a 400 naming the first server refused.

    An id already stored that no longer qualifies is dropped, not refused:
    its switch is disabled, so the owner could not otherwise save the list.
    """
    ids = list(dict.fromkeys(str(i) for i in requested))
    if not ids:
        return []
    try:
        uuids = [uuid.UUID(i) for i in ids]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid MCP server id in web_mcp_server_ids") from exc
    bound = {str(i) for i in bound_ids or []}
    stored = {str(i) for i in stored_ids or []}
    rows = {str(srv.id): srv for srv in (await db.execute(select(MCPServer).where(MCPServer.id.in_(uuids)))).scalars()}
    kept: list[str] = []
    for i in ids:
        srv = rows.get(i)
        if i in bound and srv is not None and await usable_on_widget(srv):
            kept.append(i)
        elif i in stored:
            continue
        elif i not in bound:
            raise HTTPException(
                status_code=400,
                detail="Only an MCP server the agent uses can be allowed on its public widget",
            )
        elif srv is None:
            raise HTTPException(status_code=400, detail="MCP server not found")
        else:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"MCP server '{srv.name}' cannot be used on the public widget: only a remote server "
                    "on a public address, with no headers, no OAuth, no relay and no secret in its URL, can"
                ),
            )
    return kept
