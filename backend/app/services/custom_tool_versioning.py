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

"""Custom tool versioning: record, list, read and restore snapshots.

Every write of a tool's behaviour goes through :func:`record_custom_tool_version`,
which appends a version only when a versioned field differs from the latest one.
A writer that changes an existing tool calls it twice: before the change, so a
tool with no history keeps its previous state, and after it. The highest
version number is the live tool, and a rollback is a new forward version.

``prompt_version_retention_count`` bounds the history, as for every versioned
snapshot type; locked versions are never pruned.
"""

from __future__ import annotations

import uuid
from copy import deepcopy
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.custom_tool import CustomTool
from app.models.custom_tool_version import CustomToolVersion

#: The fields a snapshot holds, with the value a tool leaving one unset behaves as.
VERSIONED_CUSTOM_TOOL_FIELDS: dict[str, Any] = {
    "description": "",
    "input_schema": None,
    "js_function": None,
    "language": "javascript",
    "timeout": 300,
    "test_cases": None,
    "test_code": None,
}

INITIAL_VERSION_MESSAGE = "Initial version"

_MAX_COMMIT_MESSAGE = 500


def _snapshot(source: CustomTool | CustomToolVersion) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name, unset in VERSIONED_CUSTOM_TOOL_FIELDS.items():
        value = getattr(source, name)
        values[name] = unset if value is None else deepcopy(value)
    return values


def _clean_message(message: str | None) -> str | None:
    cleaned = (message or "").strip()
    return cleaned[:_MAX_COMMIT_MESSAGE] or None


async def get_latest_custom_tool_version(db: AsyncSession, tool_id: uuid.UUID) -> CustomToolVersion | None:
    result = await db.execute(
        select(CustomToolVersion)
        .where(CustomToolVersion.tool_id == tool_id)
        .order_by(CustomToolVersion.version_number.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def record_custom_tool_version(
    db: AsyncSession,
    tool: CustomTool,
    *,
    author_id: uuid.UUID | None,
    commit_message: str | None = None,
) -> CustomToolVersion | None:
    """Append a snapshot of *tool* when it differs from the latest one.

    Returns the new version, or ``None`` when nothing versioned changed. A
    tool's first version is :data:`INITIAL_VERSION_MESSAGE` unless a message
    is given. Flushes; the caller commits.
    """
    # The new tool, or its pending change, must be written before the lock reads it.
    await db.flush()
    # One writer at a time per tool: two would compute the same version number.
    await db.execute(select(CustomTool.id).where(CustomTool.id == tool.id).with_for_update())
    latest = await get_latest_custom_tool_version(db, tool.id)
    values = _snapshot(tool)
    if latest is not None and _snapshot(latest) == values:
        return None
    message = _clean_message(commit_message)
    if latest is None and message is None:
        message = INITIAL_VERSION_MESSAGE
    return await _append(db, tool.id, latest, values, author_id=author_id, commit_message=message)


async def _append(
    db: AsyncSession,
    tool_id: uuid.UUID,
    latest: CustomToolVersion | None,
    values: dict[str, Any],
    *,
    author_id: uuid.UUID | None,
    commit_message: str | None,
) -> CustomToolVersion:
    version = CustomToolVersion(
        tool_id=tool_id,
        version_number=(latest.version_number if latest else 0) + 1,
        author_id=author_id,
        commit_message=commit_message,
        **values,
    )
    db.add(version)
    await db.flush()
    await _enforce_retention(db, tool_id)
    return version


async def _enforce_retention(db: AsyncSession, tool_id: uuid.UUID) -> None:
    cap = settings.prompt_version_retention_count
    if cap <= 0:
        return
    stale = await db.execute(
        select(CustomToolVersion.id)
        .where(CustomToolVersion.tool_id == tool_id, CustomToolVersion.is_locked.is_(False))
        .order_by(CustomToolVersion.version_number.desc())
        .offset(cap)
    )
    if ids := list(stale.scalars().all()):
        await db.execute(delete(CustomToolVersion).where(CustomToolVersion.id.in_(ids)))


async def list_custom_tool_versions(
    db: AsyncSession, tool_id: uuid.UUID, *, limit: int, offset: int
) -> tuple[list[CustomToolVersion], int]:
    """The tool's versions, newest first, and how many there are."""
    total = await db.scalar(
        select(func.count()).select_from(CustomToolVersion).where(CustomToolVersion.tool_id == tool_id)
    )
    result = await db.execute(
        select(CustomToolVersion)
        .where(CustomToolVersion.tool_id == tool_id)
        .order_by(CustomToolVersion.version_number.desc())
        .offset(offset)
        .limit(limit)
    )
    return list(result.scalars().all()), int(total or 0)


async def get_custom_tool_version(
    db: AsyncSession, tool_id: uuid.UUID, version_number: int
) -> CustomToolVersion | None:
    result = await db.execute(
        select(CustomToolVersion).where(
            CustomToolVersion.tool_id == tool_id, CustomToolVersion.version_number == version_number
        )
    )
    return result.scalar_one_or_none()


async def rollback_custom_tool(
    db: AsyncSession,
    tool: CustomTool,
    target: CustomToolVersion,
    *,
    author_id: uuid.UUID,
    commit_message: str | None = None,
) -> CustomToolVersion:
    """Restore *tool* from *target* and record the restoration as a new version.

    The last test report is dropped: it was about the replaced code. Flushes;
    the caller commits, and holds the tool's row lock.
    """
    # What the rollback replaces stays in the history, whoever wrote it.
    await record_custom_tool_version(db, tool, author_id=None)
    # Read before ``_append``: retention may prune the target.
    values = _snapshot(target)
    message = _clean_message(commit_message) or f"Rollback to version {target.version_number}"
    for name, value in values.items():
        setattr(tool, name, deepcopy(value))
    tool.last_test_status = None
    tool.last_test_run_at = None
    tool.last_test_results = None
    await db.flush()
    latest = await get_latest_custom_tool_version(db, tool.id)
    return await _append(db, tool.id, latest, values, author_id=author_id, commit_message=message)
