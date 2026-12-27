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

"""The route importing Google Drive files into a knowledge base (``kb_import``)."""

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_ai_enabled
from app.api.v1.kb_import import import_from_source
from app.api.v1.schemas.knowledge_base import SyncResponse
from app.core.database import get_db
from app.models.user import User
from app.services.kb_source_google_drive import GOOGLE_DRIVE, sync_google_drive

router = APIRouter()


class SyncGoogleDriveRequest(BaseModel):
    folder_id: str = "root"


@router.post(
    "/{kb_id}/sync/google-drive",
    response_model=SyncResponse,
    status_code=status.HTTP_201_CREATED,
)
async def sync_from_google_drive(
    kb_id: str,
    body: SyncGoogleDriveRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> SyncResponse:
    """Import files from Google Drive into the knowledge base."""
    return await import_from_source(
        db,
        user,
        kb_id,
        GOOGLE_DRIVE,
        lambda kb: sync_google_drive(db, kb, user.id, folder_id=body.folder_id),
        refused=lambda response: f"Google API error: {response.status_code} — {response.text[:200]}",
    )
