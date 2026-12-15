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

"""The MCP servers a visitor of an agent's public chat widget may call.

A widget visitor has no account, so by default (SEC-1) the widget calls no MCP
server. The agent's owner may allow some of the agent's own servers, one by one
(``Agent.web_mcp_server_ids``), and only a server that holds nothing a visitor
could borrow qualifies (:func:`widget_blocker`): a remote server at a public
address, reached directly from the platform, with no OAuth account, no stored
header and no credential in its URL - a public, unauthenticated MCP server
such as a documentation search.

The rule is checked when the list is saved (:func:`checked_widget_server_ids`,
which also resolves the host: every address must be public) and again on every
widget turn (:func:`widget_server_ids_to_load`): a server that gains a header,
an OAuth account or a relay group after it was allowed is left out of the
widget until it holds none again. The widget's connection to an allowed server
is held to public addresses too, on the address it connects to
(``MCPServerRuntime.public_only``), whatever the MCP server URL policy.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any, Literal

from app.core.utils import redact_secret_text
from app.tools.mcp_destinations import (REMOTE_TRANSPORTS, public_host_problem,
                                        public_url_problem)
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: Why a server cannot be allowed on a public widget; ``None`` when it can.
#: ``transport``: a stdio server runs a process on the platform;
#: ``oauth``: it carries an OAuth account; ``headers``: it sends stored
#: headers (an API key, a token); ``relay``: it is reached through a relay
#: group, from a private network; ``url_credential``: its URL carries a
#: credential; ``address``: its host is not a public address (a private or
#: loopback address, a local name, or a name resolving to one).
WidgetBlocker = Literal["transport", "oauth", "headers", "relay", "url_credential", "address"]


def _stores_headers(srv: Any) -> bool:
    ciphertext = getattr(srv, "headers_enc", None)
    if not ciphertext:
        return False
    from app.core.security import decrypt_json

    try:
        headers = decrypt_json(ciphertext)
    except Exception:
        # Unreadable: it may hold anything, so it counts as headers.
        return True
    return bool(headers)


def widget_blocker(srv: Any) -> WidgetBlocker | None:
    """Why *srv* (an ``MCPServer``) may not be called from a public widget, or ``None``."""
    if getattr(srv, "transport", None) not in REMOTE_TRANSPORTS:
        return "transport"
    if getattr(srv, "auth_mode", None) == "oauth":
        return "oauth"
    if _stores_headers(srv):
        return "headers"
    if getattr(srv, "relay_group_id", None):
        return "relay"
    url = getattr(srv, "url", None) or ""
    if redact_secret_text(url) != url:
        return "url_credential"
    if public_host_problem(url) is not None:
        return "address"
    return None


def _canonical_ids(values: Iterable[Any] | None) -> list[str]:
    """*values* as canonical UUID strings, in order, without duplicates; anything else dropped."""
    out: list[str] = []
    for value in values or []:
        try:
            canonical = str(value if isinstance(value, uuid.UUID) else uuid.UUID(str(value)))
        except (TypeError, ValueError):
            continue
        if canonical not in out:
            out.append(canonical)
    return out


def allowed_widget_server_ids(agent: Any) -> list[str]:
    """The servers the owner allowed on the widget that the agent still uses."""
    bound = set(_canonical_ids(getattr(agent, "mcp_server_ids", None)))
    return [sid for sid in _canonical_ids(getattr(agent, "web_mcp_server_ids", None)) if sid in bound]


async def checked_widget_server_ids(
    db: AsyncSession, value: Iterable[Any] | None, *, agent_mcp_server_ids: Iterable[Any] | None
) -> list[str]:
    """*value*, the servers to allow on the widget, as stored; a 400 names the first one refused.

    Each one must be a server the agent uses and one :func:`widget_blocker`
    lets through.
    """
    from app.models.mcp_server import MCPServer

    requested = list(value or [])
    if any(not _canonical_ids([v]) for v in requested):
        raise HTTPException(status_code=400, detail="web_mcp_server_ids holds a value that is not an MCP server id")
    ids = _canonical_ids(requested)
    if not ids:
        return []
    bound = set(_canonical_ids(agent_mcp_server_ids))
    if outside := [sid for sid in ids if sid not in bound]:
        raise HTTPException(
            status_code=400,
            detail=f"MCP server {outside[0]} is not one of the agent's MCP servers: add it to the agent first",
        )
    rows = (await db.execute(select(MCPServer).where(MCPServer.id.in_([uuid.UUID(sid) for sid in ids])))).scalars()
    servers = {str(srv.id): srv for srv in rows}
    for sid in ids:
        srv = servers.get(sid)
        if srv is None:
            raise HTTPException(status_code=404, detail=f"MCP server {sid} not found")
        blocker = widget_blocker(srv)
        if blocker is None and await public_url_problem(srv.url) is not None:
            blocker = "address"
        if blocker is not None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"MCP server '{srv.name}' cannot be allowed on the public widget ({blocker}): "
                    "only a remote server at a public address, with no authentication, no stored "
                    "header, no relay group and no credential in its URL can"
                ),
            )
    return ids


async def widget_server_ids_to_load(db: AsyncSession, agent: Any) -> list[str]:
    """The allowed servers that still qualify, read now: what one widget turn loads."""
    from app.models.mcp_server import MCPServer

    ids = allowed_widget_server_ids(agent)
    if not ids:
        return []
    rows = (await db.execute(select(MCPServer).where(MCPServer.id.in_([uuid.UUID(sid) for sid in ids])))).scalars()
    qualifying = {str(srv.id) for srv in rows if widget_blocker(srv) is None}
    return [sid for sid in ids if sid in qualifying]
