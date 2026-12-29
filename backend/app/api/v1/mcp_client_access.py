# SPDX-License-Identifier: Apache-2.0

"""The MCP clients the signed-in person authorized: list them, end one's access.

Mounted at ``/api/v1/mcp-client-access``. Each person reads and ends their own
only; removing a client's registration for everyone stays an administrator's
act (``mcp_clients.py``).
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.user import User
from app.services.audit import log_audit
from app.services.mcp_client_access import AuthorizedClient, end_client_access, list_authorized_clients

router = APIRouter()


class AuthorizedClientResponse(BaseModel):
    """One client the person authorized. ``client_name`` is what the client says it is, unless an
    administrator registered it."""

    model_config = ConfigDict(from_attributes=True)

    client_id: str
    client_name: str
    client_host: str | None
    registered_by_administrator: bool
    redirect_hosts: list[str]
    endpoints: list[str] | None
    authorized_at: datetime
    last_used_at: datetime


@router.get("", response_model=list[AuthorizedClientResponse])
async def list_my_authorized_clients(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[AuthorizedClient]:
    """The MCP clients holding an access the current user gave, the last used first."""
    return await list_authorized_clients(db, str(user.id))


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def end_my_client_access(
    request: Request,
    # A metadata-document client is named by a URL, hence no path parameter.
    client_id: str = Query(max_length=2048),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """End one client's access for the current user: its tokens are refused from now on.

    The user's other clients, web sessions and API keys are untouched, and so is
    the same client's access for anyone else.
    """
    if getattr(user, "impersonated_by", None) is not None:
        raise HTTPException(status_code=403, detail="Cannot end an application's access while impersonating")
    client_name = await end_client_access(str(user.id), client_id)
    if client_name is None:
        raise HTTPException(status_code=404, detail="This application has no access to end")
    await log_audit(
        db,
        user=user,
        action="revoke",
        entity_type="user",
        entity_id=user.id,
        entity_name=user.full_name,
        summary=f"Ended the access of an MCP OAuth client ({user.email})",
        details={"client_id": client_id, "client_name": client_name},
        request=request,
    )
    await db.commit()
