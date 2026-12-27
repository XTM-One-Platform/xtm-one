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

"""The OpenCRQ tool of the organization profile (#1676): the primary-asset reconcile of
Settings > Organization (``POST /inventory/opencrq-sync``,
``inventory.opencrq_primary_assets.run_sync``), run by an administrator's agent.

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

RECONCILE_TOOL = "reconcile_organization_with_opencrq"
_CRITICALITIES = ("low", "medium", "high", "very_high")


def declared_tool(*, admin: Callable[[Any], Awaitable[Any]], refusal: str, shared_context_clause: str) -> DeclaredTool:
    async def _reconcile(apply: bool = False, tenant_id: str = "", min_criticality: str = "") -> str:
        from sqlalchemy.exc import IntegrityError

        from app.core.database import async_session
        from app.services.inventory.opencrq_primary_assets import run_sync
        from app.services.organization import profile as org_context

        level = str(min_criticality or "")
        if level and level not in _CRITICALITIES:
            return f"Not run: min_criticality is one of {', '.join(_CRITICALITIES)} (empty: the saved sync's)."
        try:
            async with async_session() as db:
                person = await admin(db)
                if person is None:
                    return refusal
                # The same call and commit as the Settings > Organization route.
                plan, errors = await run_sync(
                    db, user_id=person.id, apply=bool(apply), tenant_id=str(tenant_id or ""), min_criticality=level
                )
                if plan is None:
                    return f"Not run: {'; '.join(errors)}"
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    return "Not run: another version was saved at the same time. Run the reconcile again."
                current = await org_context.current_version(db)
                return json.dumps(
                    {
                        "applied": bool(apply),
                        "plan": plan.summary(),
                        "errors": errors,
                        "version": current.version if current else None,
                    },
                    default=str,
                )
        except Exception:
            logger.warning("Organization OpenCRQ reconcile failed", exc_info=True)
            return "Error: the OpenCRQ reconcile could not run right now. Say so; nothing was changed."

    definition = ToolDefinition(
        name=RECONCILE_TOOL,
        effects=Effects.ASKS,
        description=(
            "Reconcile the primary assets with OpenCRQ's primary assets: apply false answers the "
            "plan, true saves a version of the profile (nothing is written to OpenCRQ)." + shared_context_clause
        ),
        input_schema={
            "type": "object",
            "properties": {
                "apply": {"type": "boolean"},
                "tenant_id": {"type": "string"},
                "min_criticality": {"type": "string", "enum": list(_CRITICALITIES)},
            },
        },
    )
    return definition, _reconcile
