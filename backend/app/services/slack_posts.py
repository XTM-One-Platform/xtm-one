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

"""Slack messages an assignment's own run posted (``services/agent_posts.py``).

A message is its channel id and its ``ts``.
"""

from __future__ import annotations

from typing import Any

from app.services.agent_posts import is_agent_post, record_agent_post

_PROVIDER = "slack"


async def record_slack_post(response: dict[str, Any]) -> None:
    """Record the message a successful ``chat.postMessage`` answer names."""
    if isinstance(response, dict) and response.get("ok"):
        await record_agent_post(_PROVIDER, response.get("channel"), response.get("ts"))


async def record_slack_file_shares(file: dict[str, Any]) -> None:
    """Record the messages a ``files.upload`` posted (one per channel it was shared in)."""
    shares = (file or {}).get("shares") if isinstance(file, dict) else None
    if not isinstance(shares, dict):
        return
    for scope in shares.values():
        if not isinstance(scope, dict):
            continue
        for channel, posts in scope.items():
            for post in posts if isinstance(posts, list) else []:
                if isinstance(post, dict):
                    await record_agent_post(_PROVIDER, channel, post.get("ts"))


async def is_agent_slack_post(redis: Any, channel: str, ts: str, assignment_id: object) -> bool:
    """The one lookup of the Slack poller and the Slack events endpoint."""
    return await is_agent_post(redis, _PROVIDER, channel, ts, assignment_id=assignment_id)
