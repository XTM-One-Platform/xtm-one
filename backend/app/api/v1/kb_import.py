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

"""One import of an external source into a knowledge base, started from its own route.

``POST /knowledge-bases/{id}/sync/<source>`` exists for the sources that had a
route before sync sources did: each is a published path with its own request
body, declared in ``kb_import_<source>.py`` and mounted by ``main``. What they
share is here: who may import, the log context, the relay route of the
integration read through, and what a refused read answers. A new source needs no
route: it is a sync source (``services/kb_source_registry.py``).
"""

import logging
from collections.abc import Awaitable, Callable

import httpx
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.helpers import assert_writable_knowledge_base, get_user_knowledge_base
from app.api.v1.schemas.knowledge_base import SyncResponse
from app.core.egress import egress_route
from app.core.utils import format_exception_message
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.services.kb_helpers import kb_sync_log_context
from app.services.kb_source_reader import KBSource, KBSyncTotalFailureError
from app.services.kb_sync import sync_egress_route

logger = logging.getLogger(__name__)


async def import_from_source(
    db: AsyncSession,
    user: User,
    kb_id: str,
    source: KBSource,
    read: Callable[[KnowledgeBase], Awaitable[list[str]]],
    *,
    refused: Callable[[httpx.Response], str],
) -> SyncResponse:
    """Import what *read* brings from *source* into the knowledge base.

    *refused* words the answer to a source that refused the read (HTTP 502).
    """
    kb = await get_user_knowledge_base(db, user.id, kb_id, is_admin=user.is_admin)
    await assert_writable_knowledge_base(
        db,
        kb,
        user,
        action="sync content into",
        content_action="import content into it",
    )

    # The context manager wraps the try/except (not just the read) so the
    # warnings below also carry the structured KB identifiers: an except
    # handler runs after an inner ``with`` unwinds.
    with (
        kb_sync_log_context(kb_id=kb.id, kb_name=kb.name, source_type=source.source_type),
        egress_route(await sync_egress_route(db, user.id, source.provider) if source.provider else None),
    ):
        try:
            doc_ids = await read(kb)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "%s sync HTTP error for KB '%s' (%s): %s",
                source.label,
                kb.name,
                kb.id,
                format_exception_message(exc),
            )
            raise HTTPException(status_code=502, detail=refused(exc.response)) from exc
        except KBSyncTotalFailureError as exc:
            # Raised when EVERY page failed: the aggregated errors are a clean
            # upstream failure, not a bare 500.
            logger.warning(
                "%s sync total failure for KB '%s' (%s): %s",
                source.label,
                kb.name,
                kb.id,
                format_exception_message(exc),
            )
            raise HTTPException(status_code=502, detail=str(exc)[:500]) from exc
    return SyncResponse(documents_synced=len(doc_ids), document_ids=doc_ids)
