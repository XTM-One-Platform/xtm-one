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

from app.api.deps import get_current_user, require_chat_enabled
from app.core.database import get_db
from app.core.utils import safe_uuid
from app.models.user import User
from app.services.share_principals import SharingChange
from app.tools.artifact_stream import ARTIFACT_MAX_CHARS, artifact_language
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()

#: ``FileAttachment.source`` of a revision a person saved: their own content,
#: listed as an upload of the conversation, never matched by the agents' dedup.
PERSON_REVISION_SOURCE = "chat"

#: Shares the "Shared with me" list reads, newest first.
MAX_SHARED_LISTED = 100

#: The policy of the runnable frame of an HTML artifact (#5248): the page's own
#: inline scripts and styles run, nothing reaches the network, no form posts,
#: only the platform frames it, and ``sandbox allow-scripts`` gives it an opaque
#: origin even when it is opened on its own. Sent as the enforced header in
#: every CSP mode: the middleware never replaces a policy a handler set.
ARTIFACT_FRAME_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; media-src data: blob:; form-action 'none'; base-uri 'none'; "
    "frame-ancestors 'self'; sandbox allow-scripts"
)

#: The frame's shell: no data, one script that writes the page the panel posts
#: to it (``frontend/src/components/chat-panel/artifact-runnable-page.ts``).
#: A blob: or srcdoc frame would inherit the app's policy (``script-src 'self'``)
#: and block every inline script of the page; a document served here carries
#: its own policy, which the page it writes keeps.
ARTIFACT_FRAME_PAGE = (
    '<!doctype html><html><head><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
    "</head><body><script>"
    'addEventListener("message",function(e){var d=e.data;'
    'if(e.source!==parent||!d||d.type!=="xtm-artifact-page"||typeof d.html!=="string")return;'
    "document.open();document.write(d.html);document.close();});"
    'parent.postMessage({type:"xtm-artifact-frame-ready"},"*");'
    "</script></body></html>"
)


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


class ArtifactChatRequest(BaseModel):
    """What the Chat action opens a conversation about: a stored artifact, or a text the page shows.

    ``file_id`` names a stored version (the panel, the dialog, a shared artifact);
    ``filename`` and ``content`` carry a text the page already shows that is not a
    chat file (a detection rule drafted on a case).
    """

    file_id: str | None = None
    filename: str | None = None
    content: str | None = None


class ArtifactChatResponse(BaseModel):
    #: The conversation to open, the artifact pinned in its panel.
    conversation_id: str
    #: The stored version to pin: the caller's own copy when a conversation was created.
    file_id: str
    filename: str
    #: False when the caller's own conversation already held it: the panel just focuses it.
    created: bool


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
    from app.services.presentation_sharing import (SHARING_FIELDS,
                                                   apply_sharing,
                                                   lock_for_sharing)
    from app.services.share_principals import (Principal, grant_snapshot,
                                               grants_audit)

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


async def _artifact_source(db: AsyncSession, body: ArtifactChatRequest, user: User) -> tuple[str, bytes | None, Any]:
    """The name, the text (None: read from storage) and the stored version (None for a page's text)."""
    from app.services.file_access import load_readable_file
    from app.services.file_retention import raise_if_deleted

    if body.file_id:
        file_att = await load_readable_file(db, body.file_id, user)
        raise_if_deleted(file_att)
        if artifact_language(file_att.filename) is None:
            raise HTTPException(status_code=422, detail="Only a text artifact opens in chat.")
        return file_att.filename, None, file_att
    filename = (body.filename or "").strip()
    if not filename or body.content is None:
        raise HTTPException(status_code=422, detail="Name a stored artifact, or give its name and text.")
    if artifact_language(filename) is None:
        raise HTTPException(status_code=422, detail="Only a text artifact opens in chat.")
    if len(body.content) > ARTIFACT_MAX_CHARS:
        raise HTTPException(status_code=413, detail="This artifact is too large to open in chat.")
    return filename[:255], body.content.encode("utf-8"), None


@router.post("/artifacts/chat", response_model=ArtifactChatResponse)
async def open_artifact_in_chat(
    body: ArtifactChatRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _chat_gate: None = Depends(require_chat_enabled),
) -> ArtifactChatResponse:
    """The Chat action of an artifact (#5194, slice 9): a conversation about it, the artifact pinned.

    An artifact of the caller's own conversation opens there (``created``
    false): the panel focuses it. Any other artifact the caller may read (a
    shared one, a detection rule drafted on a case) is copied into a new
    conversation of the caller's, as the caller's own file of the same name:
    the agent reads it as a file of the conversation and its edits are new
    versions of that name. The original and its conversation are never
    changed nor shared by it.
    """
    from app.models.chat import Conversation
    from app.services.builtin_tools._shared import _persist_generated_file
    from app.services.file_storage import (FileNotFoundInStorageError,
                                           file_storage)
    from app.services.general_assistant_link import general_assistant_stand_in

    filename, raw, file_att = await _artifact_source(db, body, user)
    if (
        file_att is not None
        and file_att.conversation_id is not None
        and await _conversation_owner(db, file_att.conversation_id) == user.id
    ):
        return ArtifactChatResponse(
            conversation_id=str(file_att.conversation_id),
            file_id=str(file_att.id),
            filename=filename,
            created=False,
        )
    if raw is None:
        try:
            raw = await file_storage.download(file_att.s3_object_name)
        except FileNotFoundInStorageError:
            raise HTTPException(status_code=404, detail="File not found") from None
        if len(raw.decode("utf-8", errors="replace")) > ARTIFACT_MAX_CHARS:
            raise HTTPException(status_code=413, detail="This artifact is too large to open in chat.")

    stand_in = await general_assistant_stand_in(db)
    conv = Conversation(
        user_id=user.id,
        channel="web",
        agent_id=stand_in.id if stand_in is not None else None,
        title=f"Chat: {filename}"[:500],
    )
    db.add(conv)
    await db.commit()
    saved: Any = await _persist_generated_file(
        user_id=str(user.id),
        filename=filename,
        raw_bytes=raw,
        content_type=getattr(file_att, "content_type", None),
        conversation_id=str(conv.id),
        assignment_run_id=None,
        source=PERSON_REVISION_SOURCE,
    )
    return ArtifactChatResponse(conversation_id=str(conv.id), file_id=str(saved.id), filename=filename, created=True)


@router.get("/artifacts/frame", include_in_schema=False)
async def artifact_frame() -> Response:
    """The runnable frame of an HTML artifact: no auth, no data, its own policy (#5248)."""
    return Response(
        content=ARTIFACT_FRAME_PAGE,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Security-Policy": ARTIFACT_FRAME_POLICY,
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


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
    from app.api.v1.helpers import (get_effective_permission,
                                    get_user_group_ids, user_visible_filter)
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
