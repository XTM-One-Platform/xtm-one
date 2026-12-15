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

"""Agent adoption endpoint: the Adoption view of the agent Observability tab.

``GET /api/v1/agents/{agent_id}/adoption?period=30d`` answers who uses the
agent and how much over a window (``services/agent_adoption.py`` holds every
rule). It names people, so it follows the chats rule the Observability tab
itself is shown under (``helpers.can_view_agent_chats``): an administrator,
the agent's owner, or a ``config_with_chats`` grantee.
"""

from app.api.deps import get_current_user
from app.api.v1.helpers import (can_view_agent_chats, get_user_agent,
                                get_user_group_ids)
from app.core.database import get_db
from app.models.user import User
from app.services.agent_adoption import agent_adoption
from app.services.tracing.read_store import (ANALYTICS_PERIODS,
                                             resolve_date_range)
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()

#: The fixed windows the view offers (the trace analytics windows, no custom range).
ADOPTION_PERIOD_PATTERN = f"^({'|'.join(ANALYTICS_PERIODS)})$"


class AdoptionUser(BaseModel):
    user_id: str
    name: str
    email: str | None = None
    is_active: bool
    messages: int
    conversations: int
    feedback_positive: int
    feedback_negative: int
    last_active_at: str | None = None
    first_seen_at: str | None = None


class AdoptionInactiveUser(BaseModel):
    user_id: str
    name: str
    email: str | None = None
    #: Their last message to the agent before the window, if any.
    last_active_at: str | None = None


class AdoptionChannel(BaseModel):
    channel: str
    messages: int
    conversations: int
    users: int


class AdoptionDailyPoint(BaseModel):
    date: str
    active_users: int
    messages: int


class AgentAdoptionResponse(BaseModel):
    period_start: str
    period_end: str
    #: ``company`` (every active user may use it), ``shared`` or ``private``.
    audience_scope: str
    users_with_access: int
    active_users: int
    prev_active_users: int
    active_users_change: float | None = None
    new_users: int
    lapsed_users: int
    lifetime_users: int
    adoption_rate: float | None = None
    inactive_users_count: int
    #: Named for a shared or private agent only, at most 50 (``inactive_users_count`` is the total).
    inactive_users: list[AdoptionInactiveUser]
    messages: int
    prev_messages: int
    messages_change: float | None = None
    anonymous_messages: int
    conversations: int
    prev_conversations: int
    avg_messages_per_user: float | None = None
    feedback_positive: int
    feedback_negative: int
    feedback_comments: int
    satisfaction_rate: float | None = None
    feedback_rate: float | None = None
    #: Agentic executions of the quota periods overlapping the window, counted from ``agentic_executions_since``.
    agentic_executions: int
    agentic_executions_since: str
    top_users: list[AdoptionUser]
    least_active_users: list[AdoptionUser]
    users: list[AdoptionUser]
    users_total: int
    channels: list[AdoptionChannel]
    daily: list[AdoptionDailyPoint]


@router.get("/{agent_id}/adoption", response_model=AgentAdoptionResponse)
async def get_agent_adoption(
    agent_id: str,
    period: str = Query("30d", pattern=ADOPTION_PERIOD_PATTERN),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AgentAdoptionResponse:
    """Who uses the agent over ``period``: users, messages, feedback and agentic executions."""
    user_group_ids = await get_user_group_ids(db, user.id)
    agent = await get_user_agent(db, user.id, agent_id, user_group_ids, is_admin=user.is_admin)
    if not can_view_agent_chats(user, agent, user_group_ids):
        raise HTTPException(
            status_code=403,
            detail="Agent adoption requires the agent's owner, an administrator, or a chats grant.",
        )
    start, end, prev_start, prev_end = resolve_date_range(period, None, None)
    payload = await agent_adoption(db, agent, start=start, end=end, prev_start=prev_start, prev_end=prev_end)
    return AgentAdoptionResponse(**payload)
