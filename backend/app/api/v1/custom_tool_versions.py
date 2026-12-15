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

"""Custom tool version history: list, compare, restore, lock and delete.

The history is read by whoever sees the tool, a use-only share included, as
for agents and skills; restoring a version takes the right to modify it
(``can_manage``). Deleting and locking a version are an admin's, as for every
versioned entity. No AI gate: like editing the tool, nothing here reaches a
model.
"""

from __future__ import annotations

from typing import Annotated

from app.api.deps import get_current_user, require_admin
from app.api.v1.helpers import (assert_custom_tool_not_package_origin,
                                get_manageable_entity, get_user_custom_tool,
                                parse_path_id,
                                source_managed_custom_tool_error)
from app.api.v1.schemas.versioning import (RollbackRequest,
                                           VersionDetailResponse,
                                           VersionDiffResponse,
                                           VersionListItemResponse,
                                           VersionListResponse)
from app.api.v1.versioning_helpers import to_version_detail, to_version_item
from app.core.database import get_db
from app.models.custom_tool import CustomTool
from app.models.custom_tool_version import CustomToolVersion
from app.models.user import User
from app.services.audit import log_audit
from app.services.custom_tool_versioning import (
    get_custom_tool_version, get_latest_custom_tool_version,
    list_custom_tool_versions, rollback_custom_tool)
from app.services.prompt_versioning import (build_version_diff,
                                            resolve_author_names)
from fastapi import (APIRouter, Depends, HTTPException, Path, Query, Request,
                     status)
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()

VersionNumber = Annotated[int, Path(ge=1)]


async def _visible_tool(db: AsyncSession, user: User, tool_id: str) -> CustomTool:
    return await get_user_custom_tool(db, user.id, tool_id, is_admin=user.is_admin)


async def _tool_for_admin(db: AsyncSession, tool_id: str) -> CustomTool:
    tool = await db.get(CustomTool, parse_path_id(tool_id, not_found_detail="Custom tool not found"))
    if tool is None:
        raise HTTPException(status_code=404, detail="Custom tool not found")
    return tool


async def _version_or_404(db: AsyncSession, tool: CustomTool, version_number: int) -> CustomToolVersion:
    version = await get_custom_tool_version(db, tool.id, version_number)
    if version is None:
        raise HTTPException(status_code=404, detail="Version not found")
    return version


async def _is_active(db: AsyncSession, version: CustomToolVersion) -> bool:
    latest = await get_latest_custom_tool_version(db, version.tool_id)
    return latest is not None and latest.version_number == version.version_number


async def _author_name(db: AsyncSession, version: CustomToolVersion) -> str | None:
    names = await resolve_author_names(db, [version])
    return names.get(str(version.author_id)) if version.author_id else None


@router.get("/{tool_id}/versions", response_model=VersionListResponse)
async def get_custom_tool_versions(
    tool_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    """The tool's versions, newest first."""
    tool = await _visible_tool(db, user, tool_id)
    versions, total = await list_custom_tool_versions(db, tool.id, limit=limit, offset=offset)
    latest = await get_latest_custom_tool_version(db, tool.id)
    active = latest.version_number if latest else None
    names = await resolve_author_names(db, versions)
    return VersionListResponse(
        items=[
            to_version_item(
                version,
                author_name=names.get(str(version.author_id)) if version.author_id else None,
                is_active=version.version_number == active,
            )
            for version in versions
        ],
        total=total,
    )


@router.get("/{tool_id}/versions/diff", response_model=VersionDiffResponse)
async def diff_custom_tool_versions(
    tool_id: str,
    from_version: int = Query(..., alias="from", ge=1),
    to_version: int = Query(..., alias="to", ge=1),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Line-by-line difference between two versions of the tool."""
    tool = await _visible_tool(db, user, tool_id)
    left = await _version_or_404(db, tool, from_version)
    right = await _version_or_404(db, tool, to_version)
    return VersionDiffResponse(
        **build_version_diff(
            from_content=left.content,
            to_content=right.content,
            from_version=from_version,
            to_version=to_version,
        )
    )


@router.get("/{tool_id}/versions/{version_number}", response_model=VersionDetailResponse)
async def get_custom_tool_version_detail(
    tool_id: str,
    version_number: VersionNumber,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """One version of the tool, as a text document."""
    tool = await _visible_tool(db, user, tool_id)
    version = await _version_or_404(db, tool, version_number)
    return to_version_detail(
        version, author_name=await _author_name(db, version), is_active=await _is_active(db, version)
    )


@router.post("/{tool_id}/versions/{version_number}/rollback", response_model=VersionDetailResponse)
async def rollback_custom_tool_version(
    tool_id: str,
    version_number: VersionNumber,
    body: RollbackRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Restore a previous version of the tool, recorded as a new head version."""
    tool = await get_manageable_entity(
        db, CustomTool, user, tool_id, action="edit", entity_label="Custom tool", lock=True
    )
    await assert_custom_tool_not_package_origin(db, tool.id)
    # A synced tool's content follows its repository.
    if locked := await source_managed_custom_tool_error(db, tool):
        raise HTTPException(status_code=403, detail=f"{locked}.")
    target = await _version_or_404(db, tool, version_number)
    head = await rollback_custom_tool(db, tool, target, author_id=user.id, commit_message=body.commit_message)
    await log_audit(
        db,
        user=user,
        action="rollback",
        entity_type="custom_tool",
        entity_id=tool.id,
        entity_name=tool.name,
        summary=f"Rolled back custom tool '{tool.name}' to v{version_number}",
        details={
            "rolled_back_to": version_number,
            "active_version": head.version_number,
            "rollback_note": body.commit_message,
        },
        request=request,
    )
    await db.commit()
    return to_version_detail(head, author_name=user.full_name, is_active=True)


@router.delete("/{tool_id}/versions/{version_number}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_custom_tool_version(
    tool_id: str,
    version_number: VersionNumber,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Delete a version. Admin only; never the active or a locked one."""
    tool = await _tool_for_admin(db, tool_id)
    version = await _version_or_404(db, tool, version_number)
    if await _is_active(db, version):
        raise HTTPException(status_code=409, detail="Cannot delete the active version")
    if version.is_locked:
        raise HTTPException(status_code=409, detail="Version is locked; unlock it first")
    await log_audit(
        db,
        user=user,
        action="delete",
        entity_type="custom_tool_version",
        entity_id=tool.id,
        entity_name=tool.name,
        summary=f"Deleted version v{version_number} of custom tool '{tool.name}'",
        details={"version_number": version_number},
        request=request,
    )
    await db.delete(version)
    await db.commit()


async def _set_lock(
    db: AsyncSession, user: User, tool_id: str, version_number: int, request: Request, *, locked: bool
) -> VersionListItemResponse:
    tool = await _tool_for_admin(db, tool_id)
    version = await _version_or_404(db, tool, version_number)
    version.is_locked = locked
    verb = "Locked" if locked else "Unlocked"
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="custom_tool_version",
        entity_id=tool.id,
        entity_name=tool.name,
        summary=f"{verb} version v{version_number} of custom tool '{tool.name}'",
        details={"version_number": version_number},
        request=request,
    )
    await db.commit()
    await db.refresh(version)
    return to_version_item(
        version, author_name=await _author_name(db, version), is_active=await _is_active(db, version)
    )


@router.post("/{tool_id}/versions/{version_number}/lock", response_model=VersionListItemResponse)
async def lock_custom_tool_version(
    tool_id: str,
    version_number: VersionNumber,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Protect a version from deletion and retention. Admin only."""
    return await _set_lock(db, user, tool_id, version_number, request, locked=True)


@router.post("/{tool_id}/versions/{version_number}/unlock", response_model=VersionListItemResponse)
async def unlock_custom_tool_version(
    tool_id: str,
    version_number: VersionNumber,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Lift a version's lock. Admin only."""
    return await _set_lock(db, user, tool_id, version_number, request, locked=False)
