# SPDX-License-Identifier: Apache-2.0

"""The registered MCP clients of the platform, for its administrators.

Mounted at ``/api/v1/admin/mcp-clients`` (Settings > Access and security > MCP
clients): list them, register one by hand, remove one. Registering by hand does
not depend on self-registration (``MCP_DCR_ENABLED``). A person's own list of
the clients they authorized is ``mcp_client_access.py``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.core.database import get_db
from app.models.user import User
from app.services.oauth_client_registry import (
    ClientRegistrationError,
    ClientRemovalError,
    list_mcp_clients,
    register_client_by_hand,
    remove_clients,
)

router = APIRouter()


class ClientAuthorizationResponse(BaseModel):
    at: datetime
    user_email: str | None


class McpClientResponse(BaseModel):
    """One registered MCP client. A client that registered itself chose its own name."""

    client_id: str
    client_name: str | None
    kind: str
    redirect_uris: list[str]
    created_at: datetime
    #: The newest one the audit log still holds.
    last_authorization: ClientAuthorizationResponse | None


class McpClientCreate(BaseModel):
    name: str
    redirect_uris: list[str]


@router.get("", response_model=list[McpClientResponse])
async def list_registered_clients(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Every registered MCP client, the newest first."""
    return await list_mcp_clients(db)


@router.post("", response_model=McpClientResponse, status_code=status.HTTP_201_CREATED)
async def register_mcp_client(
    body: McpClientCreate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Register a public MCP client (PKCE, no secret): the answer carries its client ID."""
    try:
        client = await register_client_by_hand(db, name=body.name, redirect_uris=body.redirect_uris, user=admin)
    except ClientRegistrationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    return client


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def remove_mcp_client(
    client_id: str = Query(max_length=255),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Remove one MCP client for everyone: its access can no longer be renewed."""
    try:
        await remove_clients(db, [client_id], user=admin, dry_run=False)
    except ClientRemovalError as exc:
        raise HTTPException(status_code=404, detail="This MCP client is not registered") from exc
    await db.commit()
