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

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.utils import safe_uuid
from app.models.user import User
from app.services.share_principals import SharingChange
from app.tools.artifact_stream import ARTIFACT_MAX_CHARS, artifact_language

router = APIRouter()

#: ``FileAttachment.source`` of a revision a person saved: their own content,
#: listed as an upload of the conversation, never matched by the agents' dedup.
PERSON_REVISION_SOURCE = "chat"

#: Shares the "Shared with me" list reads, newest first.
MAX_SHARED_LISTED = 100


class ArtifactRevisionRequest(BaseModel):
    content: str


class ArtifactSharingResponse(BaseModel):
    """Who may open an artifact, in the shape every Share dialog reads (``ShareableEntity``)."""

    conversation_id: str
    filename: str
    is_company_managed: bool = False
    access_restricted: bool = False
    shared_group_ids: list[str] = []
    shared_group_permissions: dict[str, str] | None = None
    shared_user_ids: list[str] | None = None
    shared_user_permissions: dict[str, str] | None = None
    #: The caller may change who it is shared with (the conversation's owner, an admin).
    can_manage: bool = False
    #: The caller may save a version of it.
    can_edit: bool = False


class SharedArtifactItem(BaseModel):
    """An artifact shared with the caller: its latest version, opened by file id."""

    file_id: str
    filename: str
    conversation_id: str
    owner_id: str | None
    shared_at: str | None
    permission: str


class ArtifactRevisionResponse(BaseModel):
    id: str
    filename: str
    content_type: str
    size: int
    download_url: str
    previous_file_id: str


async def _conversation_owner(db: AsyncSession, conversation_id: object) -> object | None:
    from app.models.chat import Conversation

    return (
        await db.execute(select(Conversation.user_id).where(Conversation.id == conversation_id))
    ).scalar_one_or_none()


async def may_edit_artifact(db: AsyncSession, file_att: object, user: User) -> bool:
    """Whether *user*, who may read *file_att*, may also save a version of it.

    The file's owner, the owner of the conversation it lives in, an admin, or
    a person the artifact is shared with at the ``can edit`` tier (slice 8).
    A reader through a conversation share, an organisation link, a ``can
    view`` grant or the company tier reads and exports only.
    """
    from app.api.v1.helpers import SHARE_PERMISSIONS_CONFIG
    from app.services.file_access import shared_artifact_permission

    if user.role == "admin":
        return True
    owner = getattr(file_att, "user_id", None)
    if owner is not None and owner == user.id:
        return True
    conversation_id = getattr(file_att, "conversation_id", None)
    if conversation_id is None:
        return False
    conv_owner = await _conversation_owner(db, conversation_id)
    if conv_owner is not None and conv_owner == user.id:
        return True
    return await shared_artifact_permission(db, file_att, user) in SHARE_PERMISSIONS_CONFIG


async def may_share_artifact(db: AsyncSession, file_att: object, user: User) -> bool:
    """Whether *user* may change who the artifact is shared with.

    The owner of its conversation or an admin: a share is the conversation
    owner's act, never a reader's, and the company tier stays an admin's
    (``handle_company_managed_toggle``).
    """
    if user.role == "admin":
        return True
    conversation_id = getattr(file_att, "conversation_id", None)
    if conversation_id is None:
        return False
    conv_owner = await _conversation_owner(db, conversation_id)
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


# ── Sharing (slice 8) ─────────────────────────────────────────────────────────


async def _readable_artifact(db: AsyncSession, file_id: str, user: User) -> Any:
    """The file *file_id* names, iff *user* may read it and it is a text artifact of a conversation."""
    from app.services.file_access import load_readable_file
    from app.services.file_retention import raise_if_deleted

    file_att = await load_readable_file(db, file_id, user)
    raise_if_deleted(file_att)
    if artifact_language(file_att.filename) is None or file_att.conversation_id is None:
        raise HTTPException(status_code=422, detail="Only a text artifact of a conversation can be shared.")
    return file_att


async def _share_row(db: AsyncSession, file_att: Any) -> Any:
    from app.models.chat_artifact_share import ChatArtifactShare

    return (
        await db.execute(
            select(ChatArtifactShare).where(
                ChatArtifactShare.conversation_id == file_att.conversation_id,
                ChatArtifactShare.filename == file_att.filename,
            )
        )
    ).scalar_one_or_none()


async def _sharing_payload(db: AsyncSession, file_att: Any, share: Any, user: User) -> ArtifactSharingResponse:
    payload = ArtifactSharingResponse(
        conversation_id=str(file_att.conversation_id),
        filename=file_att.filename,
        can_manage=await may_share_artifact(db, file_att, user),
        can_edit=await may_edit_artifact(db, file_att, user),
    )
    if share is None:
        return payload
    return payload.model_copy(
        update={
            "is_company_managed": bool(share.is_company_managed),
            "access_restricted": bool(share.access_restricted),
            "shared_group_ids": list(share.shared_group_ids or []),
            "shared_group_permissions": share.shared_group_permissions,
            "shared_user_ids": share.shared_user_ids,
            "shared_user_permissions": share.shared_user_permissions,
        }
    )


@router.get("/files/{file_id}/sharing", response_model=ArtifactSharingResponse)
async def get_artifact_sharing(
    file_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ArtifactSharingResponse:
    """Who may open the artifact *file_id* is a version of, and what the caller may do with it."""
    file_att = await _readable_artifact(db, file_id, user)
    return await _sharing_payload(db, file_att, await _share_row(db, file_att), user)


@router.patch("/files/{file_id}/sharing", response_model=ArtifactSharingResponse)
async def update_artifact_sharing(
    file_id: str,
    body: SharingChange,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ArtifactSharingResponse:
    """Share the artifact *file_id* is a version of with people, groups or the company.

    The deck's and the video's one sharing write (``apply_sharing``): only the
    conversation's owner or an admin reaches it, publishing stays admin-only
    inside it. The grants name the artifact, every version of it, never the
    conversation it came from.
    """
    from app.models.chat_artifact_share import ChatArtifactShare
    from app.services.audit import log_audit
    from app.services.presentation_sharing import SHARING_FIELDS, apply_sharing, lock_for_sharing
    from app.services.share_principals import Principal, grant_snapshot, grants_audit

    file_att = await _readable_artifact(db, file_id, user)
    if not await may_share_artifact(db, file_att, user):
        raise HTTPException(status_code=403, detail="Only the owner of its conversation can share this artifact.")
    share = await _share_row(db, file_att)
    if not SHARING_FIELDS & body.model_fields_set:
        return await _sharing_payload(db, file_att, share, user)
    if share is None:
        owner = await _conversation_owner(db, file_att.conversation_id)
        share = ChatArtifactShare(
            user_id=owner if owner is not None else user.id,
            conversation_id=file_att.conversation_id,
            filename=file_att.filename,
        )
        db.add(share)
        await db.flush()
    named = [
        Principal("user", str(uid), "")
        for uid in (safe_uuid(str(value)) for value in (body.shared_user_ids or []))
        if uid is not None
    ]
    await lock_for_sharing(db, share, named)
    before = grant_snapshot(share)
    await apply_sharing(db, user, share, body)
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="chat_artifact",
        entity_id=str(share.id),
        entity_name=file_att.filename,
        summary=f"Changed who can open artifact {file_att.filename}",
        details={
            "sharing_changed": True,
            "conversation_id": str(file_att.conversation_id),
            "is_company_managed": bool(share.is_company_managed),
            **grants_audit(before, share),
        },
        request=request,
    )
    await db.commit()
    await db.refresh(share)
    return await _sharing_payload(db, file_att, share, user)


@router.get("/artifacts/shared", response_model=list[SharedArtifactItem])
async def list_shared_artifacts(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[SharedArtifactItem]:
    """The artifacts shared with the caller by someone else, latest version first.

    The sidebar's "Shared with me" lists them next to the shared
    conversations; each opens in the artifact dialog by its file id. The
    caller's own artifacts are left out (they are in their conversations),
    and so is a share whose artifact has no readable version left.
    """
    from app.api.v1.helpers import get_effective_permission, get_user_group_ids, user_visible_filter
    from app.models.chat_artifact_share import ChatArtifactShare
    from app.models.file_attachment import FileAttachment

    group_ids = await get_user_group_ids(db, user.id)
    shares = (
        (
            await db.execute(
                select(ChatArtifactShare)
                .where(
                    user_visible_filter(ChatArtifactShare, user.id, group_ids),
                    ChatArtifactShare.user_id.is_distinct_from(user.id),
                )
                .order_by(ChatArtifactShare.updated_at.desc())
                .limit(MAX_SHARED_LISTED)
            )
        )
        .scalars()
        .all()
    )
    items: list[SharedArtifactItem] = []
    for share in shares:
        latest = (
            await db.execute(
                select(FileAttachment.id)
                .where(
                    FileAttachment.conversation_id == share.conversation_id,
                    FileAttachment.filename == share.filename,
                    FileAttachment.deleted_at.is_(None),
                )
                .order_by(FileAttachment.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is None:
            continue
        tier = get_effective_permission(share, user.id, group_ids) or "read_only"
        items.append(
            SharedArtifactItem(
                file_id=str(latest),
                filename=share.filename,
                conversation_id=str(share.conversation_id),
                owner_id=str(share.user_id) if share.user_id else None,
                shared_at=share.updated_at.isoformat() if share.updated_at else None,
                permission=tier,
            )
        )
    return items
