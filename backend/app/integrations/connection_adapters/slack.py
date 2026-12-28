# SPDX-License-Identifier: Apache-2.0

"""How Slack connects."""

from __future__ import annotations

import logging
from typing import Any

from app.core.egress import egress_client
from app.integrations.connection_adapter import ConnectionAdapter
from app.integrations.http import bearer_auth_headers

logger = logging.getLogger(__name__)


async def _list_channels(token: str) -> list[dict[str, Any]]:
    """The channels the token reads: public ones alone without the private scope."""
    headers = bearer_auth_headers(token)
    elements: list[dict[str, Any]] = []
    cursor: str | None = None
    channel_types = "public_channel,private_channel"
    async with egress_client(timeout=30) as client:
        while True:
            params: dict[str, str] = {
                "types": channel_types,
                "exclude_archived": "true",
                "limit": "200",
            }
            if cursor:
                params["cursor"] = cursor
            resp = await client.get(
                "https://slack.com/api/conversations.list",
                headers=headers,
                params=params,
            )
            if resp.status_code >= 400:
                logger.warning(
                    "Slack conversations.list returned HTTP %s: %s",
                    resp.status_code,
                    resp.text[:300],
                )
                return elements  # return whatever we collected so far
            data = resp.json()
            if not data.get("ok"):
                # Fallback: if groups:read scope is missing, retry with public channels only
                if data.get("error") == "missing_scope" and "private_channel" in channel_types:
                    logger.info(
                        "Slack missing groups:read scope, falling back to public channels only",
                    )
                    channel_types = "public_channel"
                    cursor = None
                    elements.clear()
                    continue
                logger.warning(
                    "Slack conversations.list returned ok=false: error=%s, needed=%s",
                    data.get("error", "unknown"),
                    data.get("needed", ""),
                )
                return elements
            for ch in data.get("channels", []):
                elements.append(
                    {
                        "id": ch.get("id", ""),
                        "name": ch.get("name", ""),
                        "group": "private" if ch.get("is_private") else "public",
                        "metadata": {
                            "channel_id": ch.get("id", ""),
                            "is_private": ch.get("is_private", False),
                            "num_members": ch.get("num_members", 0),
                        },
                    }
                )
            # Handle cursor-based pagination
            next_cursor = data.get("response_metadata", {}).get("next_cursor", "")
            if not next_cursor:
                break
            cursor = next_cursor
    return elements


ADAPTER = ConnectionAdapter(
    # OAuth v2: ``scope`` installs a bot, ``user_scope`` signs a person in, and
    # the answer nests their token under ``authed_user``.
    scope_param="user_scope",
    user_token_key="authed_user",  # noqa: S106 - a field name of the answer, not a secret
    element_listers={"slack_channel": _list_channels},
)
