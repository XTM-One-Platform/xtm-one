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

"""The person a work-item run acts for: whoever started the run that created the item."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import safe_uuid
from app.models.assignment import Assignment, AssignmentRun
from app.models.user import User


async def work_item_launcher(
    db: AsyncSession, origin_run_id: uuid.UUID | str | None, assignment: Assignment
) -> uuid.UUID | None:
    """The launcher of the item's origin run, when they can still reach *assignment*; else ``None``."""
    from app.api.v1.helpers import find_user_assignment

    run_id = safe_uuid(origin_run_id)
    if run_id is None:
        return None
    run = await db.get(AssignmentRun, run_id)
    launcher_id = run.triggered_by_user_id if run else None
    if launcher_id is None:
        return None
    launcher = await db.get(User, launcher_id)
    if launcher is None or not launcher.is_active:
        return None
    reachable = await find_user_assignment(db, launcher.id, assignment.id, is_admin=launcher.is_admin)
    return launcher.id if reachable else None
