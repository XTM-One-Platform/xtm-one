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

"""Google Drive folders as a knowledge base source (Drive API)."""

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.providers.google import DRIVE_API
from app.models.knowledge_base import KnowledgeBase
from app.services.kb_helpers import enqueue_documents
from app.services.kb_source_reader import KBSource, SyncRequest, SyncResult
from app.services.kb_sync import (
    MAX_DRIVE_FILE_SIZE_BYTES,
    _delete_stale_documents,
    _get_integration_token,
    _recount_kb_stats,
    _upsert_document,
)

logger = logging.getLogger(__name__)


async def sync_google_drive(
    db: AsyncSession,
    kb: KnowledgeBase,
    user_id: uuid.UUID | str,
    folder_id: str = "root",
    integration_id: str | None = None,
    *,
    sync_source_id: str | None = None,
) -> list[str]:
    """Sync files from Google Drive into a knowledge base (full-refresh).

    Args:
        folder_id: Google Drive folder ID (default: 'root' for My Drive).
        integration_id: Explicit integration to use (optional).
        sync_source_id: The :class:`KBSyncSource` behind this sync, owner
            of the documents it imports; None for a one-shot import.

    Returns list of all synced document IDs.
    """
    token = await _get_integration_token(db, user_id, "google", integration_id=integration_id)
    headers = {"Authorization": f"Bearer {token}"}

    all_doc_ids: set[str] = set()
    embed_doc_ids: list[str] = []

    supported_mimes = {
        "text/plain",
        "text/markdown",
        "text/csv",
        "text/html",
        "application/json",
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    google_export = {
        "application/vnd.google-apps.document": ("text/plain", ".txt"),
        "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
        "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
    }

    from collections import deque

    async with egress_client(timeout=60) as client:
        # BFS queue: (folder_id, path_prefix) for recursive traversal
        folder_queue: deque[tuple[str, str]] = deque([(folder_id, "")])

        while folder_queue:
            current_folder_id, path_prefix = folder_queue.popleft()
            query = f"'{current_folder_id}' in parents and trashed = false"
            page_token: str | None = None
            while True:
                params: dict = {
                    "q": query,
                    "fields": "nextPageToken,files(id,name,mimeType,size,webViewLink)",
                    "pageSize": 100,
                }
                if page_token:
                    params["pageToken"] = page_token
                resp = await client.get(
                    f"{DRIVE_API}/files",
                    headers=headers,
                    params=params,
                )
                resp.raise_for_status()
                data = resp.json()
                files = data.get("files", [])
                page_token = data.get("nextPageToken")

                for f in files:
                    name = f.get("name", "")
                    mime = f.get("mimeType", "")
                    file_id = f.get("id")
                    if not file_id:
                        continue

                    # Recurse into subfolders
                    if mime == "application/vnd.google-apps.folder":
                        subfolder_prefix = f"{path_prefix}{name}/" if path_prefix else f"{name}/"
                        folder_queue.append((file_id, subfolder_prefix))
                        continue

                    warning: str | None = None
                    try:
                        if mime in google_export:
                            export_mime, ext = google_export[mime]
                            export_resp = await client.get(
                                f"{DRIVE_API}/files/{file_id}/export",
                                headers=headers,
                                params={"mimeType": export_mime},
                            )
                            export_resp.raise_for_status()
                            content = export_resp.text
                            doc_name = f"{name}{ext}" if not name.endswith(ext) else name

                        elif mime in supported_mimes:
                            size = int(f.get("size", 0))
                            if size > MAX_DRIVE_FILE_SIZE_BYTES:
                                continue
                            dl_resp = await client.get(
                                f"{DRIVE_API}/files/{file_id}",
                                headers=headers,
                                params={"alt": "media"},
                            )
                            dl_resp.raise_for_status()

                            if mime == "application/pdf" or mime.endswith("document"):
                                from app.services.chunking import (
                                    extract_text_from_file_async,
                                    extraction_warning_async,
                                )

                                # Off-loop: see Drive sync above.
                                content = await extract_text_from_file_async(dl_resp.content, name)
                                warning = await extraction_warning_async(dl_resp.content, name, content)
                                if warning:
                                    logger.warning(
                                        "Google Drive sync: %s may be incomplete: %s",
                                        name,
                                        warning,
                                    )
                            else:
                                content = dl_resp.text
                            doc_name = name
                        else:
                            continue

                        # Include path prefix for documents in subfolders
                        display_name = f"{path_prefix}{doc_name}" if path_prefix else doc_name

                        web_url = f.get("webViewLink", "")
                        async with db.begin_nested():
                            doc, needs_embed = await _upsert_document(
                                db,
                                kb,
                                display_name,
                                content,
                                "google_drive",
                                source_url=web_url,
                                sync_source_id=sync_source_id,
                                extraction_warning=warning,
                            )
                            if doc:
                                all_doc_ids.add(str(doc.id))
                                if needs_embed:
                                    embed_doc_ids.append(str(doc.id))

                    except Exception as e:
                        logger.warning(
                            "Failed to sync Google Drive file %s: %s",
                            name,
                            format_exception_message(e),
                        )

                if not page_token:
                    break

    deleted = await _delete_stale_documents(db, kb, "google_drive", all_doc_ids, sync_source_id=sync_source_id)
    await _recount_kb_stats(db, kb, content_changed=bool(embed_doc_ids or deleted))
    await db.commit()
    await enqueue_documents(embed_doc_ids)

    if deleted:
        logger.info(
            "Google Drive sync: removed %d stale document(s) from KB '%s'",
            deleted,
            kb.name,
        )
    return list(all_doc_ids)


class GoogleDriveSource(KBSource):
    source_type = "google-drive"
    label = "Google Drive"
    provider = "google"

    async def sync(self, request: SyncRequest) -> SyncResult:
        return SyncResult(
            await sync_google_drive(
                request.db,
                request.kb,
                request.user_id,
                folder_id=request.config.get("folder_id", "root"),
                integration_id=request.integration_id,
                sync_source_id=request.source_id,
            )
        )


GOOGLE_DRIVE = GoogleDriveSource()
