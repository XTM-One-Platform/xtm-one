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

"""The route importing OneDrive or SharePoint files into a knowledge base (``kb_import``)."""

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_ai_enabled
from app.api.v1.kb_import import import_from_source
from app.api.v1.schemas.knowledge_base import SyncResponse
from app.core.database import get_db
from app.models.user import User
from app.services.kb_source_microsoft_drive import MICROSOFT_DRIVE, sync_microsoft_drive

router = APIRouter()


class SyncDriveRequest(BaseModel):
    folder_path: str = "/"
    site_id: str | None = None  # SharePoint site ID (omit for OneDrive)
    recursive: bool = False  # Whether to recurse into subfolders


@router.post(
    "/{kb_id}/sync/microsoft-drive",
    response_model=SyncResponse,
    status_code=status.HTTP_201_CREATED,
)
async def sync_from_microsoft_drive(
    kb_id: str,
    body: SyncDriveRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> SyncResponse:
    """Import files from OneDrive or SharePoint into the knowledge base."""
    return await import_from_source(
        db,
        user,
        kb_id,
        MICROSOFT_DRIVE,
        lambda kb: sync_microsoft_drive(
            db, kb, user.id, folder_path=body.folder_path, site_id=body.site_id, recursive=body.recursive
        ),
        refused=lambda response: f"Microsoft API error: {response.status_code} — {response.text[:200]}",
    )
