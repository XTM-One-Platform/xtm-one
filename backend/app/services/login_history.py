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

"""Login history: each person's own last successful sign-ins, read from the audit log.

A sign-in is an ``audit_logs`` row with ``action = 'login'`` on ``entity_type =
'user'`` that names how the person authenticated in ``details.login_method``.
Only those methods of :data:`HISTORY_METHODS` are listed: a consent given on an
existing session (``mcp_oauth_session``) authenticated nobody, and a row without
a method cannot say whether a second factor was still pending, so it is left out.

How many are shown is ``platform_settings.login_history_count``, platform-wide;
``0`` hides the history. Enterprise Edition: the routes refuse without a licence.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditLog

#: Default number shown, also the column's server default.
DEFAULT_LOGIN_HISTORY_COUNT = 5
#: Upper bound of the setting.
MAX_LOGIN_HISTORY_COUNT = 50
#: ``details.login_method`` values listed. ``desktop`` is the confirmation that
#: hands a session to a machine: it follows the browser sign-in it was confirmed
#: from, so both show, and a confirmation sent twice at once shows twice.
HISTORY_METHODS = ("local", "oidc", "saml", "desktop", "mcp_oauth")


def login_history_count(value: int | None) -> int:
    """The effective number shown for a stored setting: the default when unset, clamped to the bounds."""
    if value is None:
        return DEFAULT_LOGIN_HISTORY_COUNT
    return max(0, min(MAX_LOGIN_HISTORY_COUNT, int(value)))


async def recent_sign_ins(db: AsyncSession, user_id: uuid.UUID, limit: int) -> list[Any]:
    """The person's last *limit* successful sign-ins, most recent first."""
    if limit <= 0:
        return []
    method = AuditLog.details["login_method"].as_string()
    rows = await db.execute(
        select(AuditLog.id, AuditLog.created_at, method.label("method"))
        .where(
            AuditLog.user_id == user_id,
            # Written into the SQL so the plan can use ``ix_audit_logs_sign_ins``.
            AuditLog.action == literal("login", literal_execute=True),
            AuditLog.entity_type == literal("user", literal_execute=True),
            method.in_(HISTORY_METHODS),
        )
        .order_by(AuditLog.created_at.desc())
        .limit(limit)
    )
    return list(rows.all())


def sign_ins_to_keep(stored_count: int | None) -> int:
    """How many listed sign-ins per person outlive the audit log retention window.

    As many as the history shows, never fewer than one (the last sign-in stays
    known). Whatever the licence says: a purge cannot be undone, so a lapsed or
    momentarily unreadable licence must not decide what it deletes.
    """
    return max(1, login_history_count(stored_count))
