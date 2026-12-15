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

"""Login history endpoints: one's own last sign-ins, and the platform-wide number shown (Enterprise Edition)."""

from datetime import datetime

from app.api.deps import (get_current_user, require_admin,
                          require_agentic_ai_licensed)
from app.api.v1.platform_settings_helpers import (get_platform_settings,
                                                  peek_platform_settings)
from app.core.database import get_db
from app.models.user import User
from app.services.audit import log_audit
from app.services.login_history import (MAX_LOGIN_HISTORY_COUNT,
                                        login_history_count, recent_sign_ins)
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(dependencies=[Depends(require_agentic_ai_licensed)])


class LoginHistoryEntry(BaseModel):
    id: str
    signed_in_at: datetime
    method: str


class LoginHistoryResponse(BaseModel):
    #: Number of sign-ins shown platform-wide; 0 = the history is hidden.
    limit: int
    entries: list[LoginHistoryEntry]


class LoginHistorySettings(BaseModel):
    count: int = Field(ge=0, le=MAX_LOGIN_HISTORY_COUNT)


@router.get("", response_model=LoginHistoryResponse)
async def get_my_login_history(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The caller's own last successful sign-ins; never anyone else's."""
    ps = await peek_platform_settings(db)
    limit = login_history_count(getattr(ps, "login_history_count", None))
    rows = await recent_sign_ins(db, user.id, limit)
    return LoginHistoryResponse(
        limit=limit,
        entries=[LoginHistoryEntry(id=str(row.id), signed_in_at=row.created_at, method=row.method) for row in rows],
    )


@router.get("/settings", response_model=LoginHistorySettings)
async def get_login_history_settings(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    ps = await peek_platform_settings(db)
    return LoginHistorySettings(count=login_history_count(getattr(ps, "login_history_count", None)))


@router.put("/settings", response_model=LoginHistorySettings)
async def update_login_history_settings(
    body: LoginHistorySettings,
    request: Request,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    ps = await get_platform_settings(db)
    previous = login_history_count(ps.login_history_count)
    ps.login_history_count = body.count
    if previous != body.count:
        await log_audit(
            db,
            user=admin,
            action="update",
            entity_type="settings",
            summary=f"Changed the number of sign-ins shown in login history from {previous} to {body.count}",
            details={"login_history_count": {"old": previous, "new": body.count}},
            request=request,
        )
    await db.commit()
    return body
