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

"""The route importing Notion pages into a knowledge base (``kb_import``)."""

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_ai_enabled
from app.api.v1.kb_import import import_from_source
from app.api.v1.schemas.knowledge_base import SyncResponse
from app.core.database import get_db
from app.models.user import User
from app.services.kb_source_notion import NOTION, sync_notion_pages

router = APIRouter()


class SyncNotionRequest(BaseModel):
    page_ids: list[str] | None = None
    search_query: str | None = None


@router.post(
    "/{kb_id}/sync/notion",
    response_model=SyncResponse,
    status_code=status.HTTP_201_CREATED,
)
async def sync_from_notion(
    kb_id: str,
    body: SyncNotionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> SyncResponse:
    """Import pages from Notion into the knowledge base."""
    return await import_from_source(
        db,
        user,
        kb_id,
        NOTION,
        lambda kb: sync_notion_pages(db, kb, user.id, page_ids=body.page_ids, search_query=body.search_query),
        refused=lambda response: f"Notion API error: {response.status_code} — {response.text[:200]}",
    )
