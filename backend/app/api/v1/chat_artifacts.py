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

"""A person's edit of a chat artifact, saved as its next version (#5194, slice 7).

``POST /api/v1/chat/files/{id}/revisions`` with ``{"content": "..."}``: the
artifact panel's Edit mode saves the whole new text. The revision is a new
stored file of the same name in the same conversation, exactly as
``edit_file_content`` writes one for the agent (the file store with revisions
is the artifact store), authored by the person (``user_id``, source ``chat``),
so the agent's next edit starts from it. The original is kept unchanged.

Who may save: whoever may read the file (``load_readable_file``, 404
otherwise) AND may change it: the file's owner, the owner of its conversation,
or an admin. A reader through a share or an organisation link reads only
(403). Only an artifact text format is accepted (422), at most
``ARTIFACT_MAX_CHARS`` characters (413). No model call: a person's own data.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.user import User
from app.tools.artifact_stream import ARTIFACT_MAX_CHARS, artifact_language

router = APIRouter()

#: ``FileAttachment.source`` of a revision a person saved: their own content,
#: listed as an upload of the conversation, never matched by the agents' dedup.
PERSON_REVISION_SOURCE = "chat"


class ArtifactRevisionRequest(BaseModel):
    content: str


class ArtifactRevisionResponse(BaseModel):
    id: str
    filename: str
    content_type: str
    size: int
    download_url: str
    previous_file_id: str


async def may_edit_artifact(db: AsyncSession, file_att: object, user: User) -> bool:
    """Whether *user*, who may read *file_att*, may also save a version of it.

    The file's owner, the owner of the conversation it lives in, or an admin.
    A reader through a share or an organisation link reads and exports only.
    """
    if user.role == "admin":
        return True
    owner = getattr(file_att, "user_id", None)
    if owner is not None and owner == user.id:
        return True
    conversation_id = getattr(file_att, "conversation_id", None)
    if conversation_id is None:
        return False
    from app.models.chat import Conversation

    conv_owner = (
        await db.execute(select(Conversation.user_id).where(Conversation.id == conversation_id))
    ).scalar_one_or_none()
    return conv_owner is not None and conv_owner == user.id


@router.post("/files/{file_id}/revisions", response_model=ArtifactRevisionResponse)
async def save_artifact_revision(
    file_id: str,
    body: ArtifactRevisionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ArtifactRevisionResponse:
    from app.services.builtin_tools._shared import _persist_generated_file
    from app.services.chat_messages import attachment_download_url
    from app.services.file_access import load_readable_file
    from app.services.file_retention import raise_if_deleted

    file_att = await load_readable_file(db, file_id, user)
    raise_if_deleted(file_att)
    if artifact_language(file_att.filename) is None:
        raise HTTPException(status_code=422, detail="Only a text artifact can be edited here.")
    if not await may_edit_artifact(db, file_att, user):
        raise HTTPException(status_code=403, detail="You can read this artifact but not change it.")
    if len(body.content) > ARTIFACT_MAX_CHARS:
        raise HTTPException(status_code=413, detail="This artifact is too large to save from the editor.")

    saved: Any = await _persist_generated_file(
        user_id=str(user.id),
        filename=file_att.filename,
        raw_bytes=body.content.encode("utf-8"),
        content_type=file_att.content_type,
        conversation_id=str(file_att.conversation_id) if file_att.conversation_id else None,
        assignment_run_id=str(file_att.assignment_run_id) if file_att.assignment_run_id else None,
        source=PERSON_REVISION_SOURCE,
    )
    return ArtifactRevisionResponse(
        id=str(saved.id),
        filename=saved.filename,
        content_type=saved.content_type,
        size=saved.size,
        download_url=attachment_download_url(str(saved.id)),
        previous_file_id=str(file_att.id),
    )
