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

"""The OpenCTI tool of the organization profile (#1801): the link of a tracked organization
to its OpenCTI Organization, as Settings > Organization makes it (``organization/opencti.py``),
run by an administrator's agent.

Registered in :mod:`app.services.organization.agent_tools`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.tools.base import ToolDefinition
from app.tools.effects import Effects

if TYPE_CHECKING:
    from app.services.organization.agent_tools import DeclaredTool

logger = logging.getLogger(__name__)

LINK_TOOL = "link_tracked_organization_to_opencti"


def declared_tool(*, admin: Callable[[Any], Awaitable[Any]], refusal: str, shared_context_clause: str) -> DeclaredTool:
    """*shared_context_clause* is left out: the link changes no text an agent reads."""

    async def _link_opencti(organization: str = "", identity_id: str = "", create: bool = False) -> str:
        from app.core.database import async_session
        from app.services import organizations as orgs
        from app.services.organization.monitoring import after_link_change
        from app.services.organization.opencti import link_identity, opencti_gql

        if not str(organization or "").strip():
            return "Not linked: name the tracked organization (name or id)."
        wanted = str(identity_id or "").strip()
        if not wanted and not create:
            return "Not linked: give the OpenCTI Organization id, or create true to create one named like it."
        try:
            async with async_session() as db:
                person = await admin(db)
                if person is None:
                    return refusal
                target = await orgs.resolve(db, str(organization))
                if target is None or target.role != "tracked":
                    return f"Not linked: no tracked organization is named {organization!r} (or several are)."
                gql = await opencti_gql(db, str(person.id))
                if isinstance(gql, str):
                    return f"Not linked: {gql}."
                # The same service as Settings > Organization (POST /organizations/ID/opencti-identity).
                try:
                    linked, type_set = await link_identity(
                        gql, name=target.name, relationship=target.relationship or "", identity_id=wanted, create=create
                    )
                except (LookupError, RuntimeError, ValueError) as exc:
                    return f"Not linked: {str(exc)[:300]}"
                target.opencti_organization_id = linked
                await after_link_change(db, target)
                await db.commit()
                return json.dumps(
                    {
                        "organization": target.name,
                        "organization_id": str(target.id),
                        "opencti_organization_id": linked,
                        "organization_type_set": type_set,
                    }
                )
        except Exception:
            logger.warning("Tracked organization OpenCTI link failed", exc_info=True)
            return "Error: the OpenCTI link could not be saved right now. Say so; nothing was changed."

    definition = ToolDefinition(
        name=LINK_TOOL,
        effects=Effects.ADDS,
        description="Link a tracked organization to an OpenCTI Organization: id or create.",
        input_schema={
            "type": "object",
            "properties": {
                "organization": {"type": "string"},
                "identity_id": {"type": "string"},
                "create": {"type": "boolean"},
            },
            "required": ["organization"],
        },
    )
    return definition, _link_opencti
