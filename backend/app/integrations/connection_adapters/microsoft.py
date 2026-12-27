# SPDX-License-Identifier: Apache-2.0

"""How Microsoft 365 connects."""

from __future__ import annotations

import logging
from typing import Any

from app.core.egress import egress_client
from app.integrations.connection_adapter import ConnectionAdapter
from app.integrations.http import bearer_auth_headers

logger = logging.getLogger(__name__)


async def _list_teams_channels(token: str) -> list[dict[str, Any]]:
    """The channels of every team the signed-in person joined."""
    from app.api.v1.graph_pagination import paginate_graph_collection
    from app.integrations.providers.microsoft import GRAPH_API

    headers = bearer_auth_headers(token)
    elements: list[dict[str, Any]] = []
    async with egress_client(timeout=30) as client:
        teams = await paginate_graph_collection(
            client,
            initial_url=f"{GRAPH_API}/me/joinedTeams",
            headers=headers,
            select_fields="id,displayName",
            top=None,
            max_pages=50,
            logger=logger,
            error_prefix=(
                "Failed to list joined Teams. "
                "Ensure Team.ReadBasic.All scope is granted — the user may need to re-authorize."
            ),
            truncate_prefix="Teams channel listing",
        )
        if not teams:
            return []

        for team in teams:
            team_id = team.get("id", "")
            team_name = team.get("displayName", "Untitled")
            channels = await paginate_graph_collection(
                client,
                initial_url=f"{GRAPH_API}/teams/{team_id}/channels",
                headers=headers,
                select_fields="id,displayName,membershipType",
                # The /teams/{id}/channels endpoint rejects $top with
                # HTTP 400 — omit it. The helper also
                # self-heals if $top ever leaks back in.
                top=None,
                max_pages=50,
                logger=logger,
                error_prefix=(
                    f"Failed to list channels for team {team_name}. Ensure Channel.ReadBasic.All scope is granted."
                ),
                truncate_prefix=f"Teams channel listing for team {team_name}",
            )
            for ch in channels:
                elements.append(
                    {
                        "id": f"{team_id}:{ch.get('id', '')}",
                        "name": ch.get("displayName", "Untitled"),
                        "group": team_name,
                        "metadata": {
                            "team_id": team_id,
                            "team_name": team_name,
                            "channel_id": ch.get("id", ""),
                            "membership_type": ch.get("membershipType", "standard"),
                        },
                    }
                )
    return elements


ADAPTER = ConnectionAdapter(element_listers={"teams_channel": _list_teams_channels})
