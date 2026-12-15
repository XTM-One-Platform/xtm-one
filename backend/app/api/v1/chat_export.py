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

"""A conversation exported as Markdown or PDF, and a document artifact as PDF or DOCX.

``GET /api/v1/chat/conversations/{id}/export?format=markdown|pdf``: readable by
whoever may read the conversation (``chat.resolve_conversation_for_read``: the
owner, a share, an org link), the unreadable answered exactly like the unknown
(404). The document is ``services/conversation_export.py``'s; a PDF render is
counted against the caller's export budget, like a deck's or a report's.

``GET /api/v1/chat/files/{id}/export?format=pdf|docx``: a Markdown or HTML
artifact (a stored text file the chat panel shows) rendered by the renderers
``generate_file`` uses (``pdf_render.render_text_to_pdf``,
``docx_render.render_text_to_docx``), readable by whoever may read the file
(``file_access.load_readable_file``, 404 otherwise); any other format is 422,
a text past ``ARTIFACT_MAX_CHARS`` is 413; same export budget.
"""

from __future__ import annotations

from app.api.deps import get_current_user
from app.core.database import get_db, release_db_connection_before_loop
from app.core.utils import build_content_disposition
from app.models.user import User
from app.services.conversation_export import (conversation_markdown,
                                              conversation_pdf,
                                              export_filename, export_messages)
from app.services.file_responses import NO_STORE_CACHE_CONTROL
from app.tools.artifact_stream import ARTIFACT_MAX_CHARS, artifact_language
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

# The artifact languages a document renderer takes: the rest stay a source download.
RENDERABLE_ARTIFACT_LANGUAGES = frozenset({"markdown", "html"})
_RENDERED_MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

router = APIRouter()


@router.get("/conversations/{conversation_id}/export")
async def export_conversation(
    conversation_id: str,
    format: str = Query("markdown", pattern="^(markdown|pdf)$"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    from app.api.v1.chat import resolve_conversation_for_read

    conv, _access = await resolve_conversation_for_read(conversation_id, user, db)
    messages, truncated = await export_messages(db, conv.id)
    title = conv.title or "Conversation"
    markdown = conversation_markdown(title, messages, truncated=truncated)
    filename = export_filename(title, format)
    headers = {
        "Content-Disposition": build_content_disposition(filename),
        "Cache-Control": NO_STORE_CACHE_CONTROL,
    }
    if format == "markdown":
        return Response(content=markdown.encode("utf-8"), media_type="text/markdown; charset=utf-8", headers=headers)

    from app.services.presentation_export import enforce_export_rate_limit

    await enforce_export_rate_limit(user.id)
    await release_db_connection_before_loop(db)
    try:
        pdf = await conversation_pdf(title, markdown)
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="The platform could not render the PDF. Try again later, or export as Markdown."
        ) from exc
    return Response(content=pdf, media_type="application/pdf", headers=headers)


def artifact_export_filename(filename: str, export_format: str) -> str:
    """*filename* with its extension replaced by *export_format*."""
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    return f"{(stem.strip() or 'artifact')[:120]}.{export_format}"


@router.get("/files/{file_id}/export")
async def export_artifact(
    file_id: str,
    format: str = Query(..., pattern="^(pdf|docx)$"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    from app.services.file_access import load_readable_file
    from app.services.file_retention import raise_if_deleted
    from app.services.file_storage import (FileNotFoundInStorageError,
                                           file_storage)

    file_att = await load_readable_file(db, file_id, user)
    raise_if_deleted(file_att)
    if artifact_language(file_att.filename) not in RENDERABLE_ARTIFACT_LANGUAGES:
        raise HTTPException(status_code=422, detail="Only a Markdown or HTML artifact renders as PDF or DOCX.")
    filename = file_att.filename
    object_name = file_att.s3_object_name

    from app.services.presentation_export import enforce_export_rate_limit

    await enforce_export_rate_limit(user.id)
    await release_db_connection_before_loop(db)
    try:
        data = await file_storage.download(object_name)
    except FileNotFoundInStorageError:
        raise HTTPException(status_code=404, detail="File not found") from None
    text = data.decode("utf-8", errors="replace")
    if len(text) > ARTIFACT_MAX_CHARS:
        raise HTTPException(
            status_code=413, detail="This artifact is too large to render. Download its source instead."
        )
    title = filename.rsplit(".", 1)[0] if "." in filename else filename
    try:
        if format == "pdf":
            from app.services.pdf_render import render_text_to_pdf

            rendered = await render_text_to_pdf(text, title=title)
        else:
            from app.services.docx_render import render_text_to_docx

            rendered = await render_text_to_docx(text, title=title)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="The platform could not render the document. Try again later, or download its source.",
        ) from exc
    headers = {
        "Content-Disposition": build_content_disposition(artifact_export_filename(filename, format)),
        "Cache-Control": NO_STORE_CACHE_CONTROL,
    }
    return Response(content=rendered, media_type=_RENDERED_MEDIA_TYPES[format], headers=headers)
