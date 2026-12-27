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

"""The Microsoft Graph events (``services/graph_event_polls.py``), polled when no Graph subscription delivers them."""

from __future__ import annotations

from typing import Any

from app.integrations.poll_adapter import PollAdapter, PollRequest
from app.services import graph_event_polls as graph
from app.services.integration_event_filters import trigger_filter

_TEAMS_EVENTS = ("new_teams_message", "new_teams_reply", "new_teams_chat_message")


async def _poll_mail(request: PollRequest) -> list[dict[str, Any]]:
    return await graph.poll_emails(
        request.credential, request.assignment, request.redis, request.http, integration_id=request.integration_id
    )


async def _poll_channels(request: PollRequest) -> list[dict[str, Any]]:
    filter_config = (request.assignment.trigger_config or {}).get("filter") or {}
    scope = filter_config.get("scope") or {}
    channels = scope.get("teams_channel") or filter_config.get("channels", [])
    poll = graph.poll_teams_replies if request.event == "new_teams_reply" else graph.poll_teams
    return await poll(request.credential, channels, request.assignment, request.redis, request.http)


async def _poll_chats(request: PollRequest) -> list[dict[str, Any]]:
    chat_ids = trigger_filter(getattr(request.assignment, "trigger_config", None)).get("chat_ids") or []
    return await graph.poll_chat_messages(request.credential, chat_ids, request.assignment, request.redis, request.http)


async def _poll_calendar(request: PollRequest) -> list[dict[str, Any]]:
    return await graph.poll_calendar_changes(request.credential, request.assignment, request.redis, request.http)


async def _poll_flags(request: PollRequest) -> list[dict[str, Any]]:
    return await graph.poll_flag_changes(
        request.credential, request.assignment, request.redis, request.http, integration_id=request.integration_id
    )


async def _poll_tasks(request: PollRequest) -> list[dict[str, Any]]:
    return await graph.poll_todo_changes(request.credential, request.assignment, request.redis, request.http)


ADAPTER = PollAdapter(
    intervals={
        "new_email": 300,
        **dict.fromkeys(_TEAMS_EVENTS, 300),
        "calendar_event_changed": 300,
        "email_flag_changed": 300,
        # A task a person adds is picked up within the minute when no Graph
        # subscription delivers it (a list named by name, no public URL).
        "todo_task_changed": 60,
    },
    polls={
        "new_email": _poll_mail,
        "new_teams_message": _poll_channels,
        "new_teams_reply": _poll_channels,
        "new_teams_chat_message": _poll_chats,
        "calendar_event_changed": _poll_calendar,
        "email_flag_changed": _poll_flags,
        "todo_task_changed": _poll_tasks,
    },
    mailbox_addresses=graph.mailbox_addresses,
    event_filters={
        **dict.fromkeys(_TEAMS_EVENTS, graph.teams_filter_reason),
        "calendar_event_changed": graph.calendar_filter_reason,
        "todo_task_changed": graph.todo_filter_reason,
    },
    exclusive_events=frozenset({*_TEAMS_EVENTS, "calendar_event_changed", "todo_task_changed"}),
)
