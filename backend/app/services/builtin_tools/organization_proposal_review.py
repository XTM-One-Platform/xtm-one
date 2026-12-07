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

"""Review the organization proposals from a tool: the Settings > Organization review, for an administrator (#3946).

``list_organization_proposals`` and ``decide_organization_proposal`` are the
agent side of ``GET /organization-context/proposals`` and ``POST
/organization-context/proposals/{id}/decide``: the same service
(``services/organization_context_proposals.py``), the same rules (a proposal
already decided, an entry not in it and a stale version are refused), the
administrator check re-read at each call. A decision is audited. Offered on
the platform tools MCP server (``/mcp/xtm``), so an administrator's agent of
another instance decides a proposal without asking a person to open the page.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition

from ._shared import logger

LIST_PROPOSALS_TOOL = "list_organization_proposals"
DECIDE_PROPOSAL_TOOL = "decide_organization_proposal"
ORGANIZATION_PROPOSAL_REVIEW_TOOLS: tuple[str, ...] = (LIST_PROPOSALS_TOOL, DECIDE_PROPOSAL_TOOL)
_SOURCE = "builtin:organization_proposals"
NOT_ADMIN = (
    "Refused: reviewing an organization proposal is for an administrator, as in Settings > Organization, "
    "and the person this call acts for is not one. Nothing was read or changed."
)
_STATUSES = ("pending", "accepted", "rejected")


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _row(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "organization_id": str(row.organization_id) if row.organization_id else None,
        "kind": row.kind,
        "status": row.status,
        "proposals": list(row.proposals or []),
        "based_on_version": row.based_on_version,
        "created_at": row.created_at,
    }


def build_organization_proposal_review_tools(*, user_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The two review tools, acting for *user_id*; the administrator check is re-read at each call."""
    try:
        scope: uuid.UUID | None = uuid.UUID(str(user_id))
    except ValueError:
        scope = None

    async def _admin(db: Any) -> Any:
        from app.models.user import User

        user = await db.get(User, scope) if scope else None
        return user if user is not None and getattr(user, "is_admin", False) else None

    async def _list(status: str = "pending", limit: int = 50) -> str:
        from app.core.database import async_session
        from app.services.organization_context_proposals import list_proposals

        if status not in _STATUSES:
            return f"status must be one of: {', '.join(_STATUSES)}."
        async with async_session() as db:
            if await _admin(db) is None:
                return NOT_ADMIN
            rows = await list_proposals(db, status=status, limit=max(1, min(int(limit or 50), 200)))
            return _dump({"status": status, "count": len(rows), "proposals": [_row(r) for r in rows]})

    async def _decide(proposal_id: str = "", accept: list[str] | None = None) -> str:
        from app.core.database import async_session
        from app.models.organization_context import OrganizationContextProposal
        from app.services import organization_context_proposals as proposals
        from app.services.audit import log_audit

        try:
            wanted_id = uuid.UUID(str(proposal_id).strip())
        except ValueError:
            return "proposal_id must be the id list_organization_proposals answers. Nothing was changed."
        names = [str(a).strip() for a in (accept or []) if str(a).strip()]
        async with async_session() as db:
            admin = await _admin(db)
            if admin is None:
                return NOT_ADMIN
            row = await db.get(OrganizationContextProposal, wanted_id, with_for_update=True)
            if row is None:
                return "No such proposal. Nothing was changed."
            if row.status != "pending":
                return f"This proposal is already {row.status}. Nothing was changed."
            try:
                # A new tracked organization keeps the platform link its draft pre-set.
                outcome = await proposals.decide(db, row, admin_user_id=admin.id, accept=names)
                await log_audit(
                    db,
                    user=admin,
                    action="update",
                    entity_type="organization_context",
                    entity_id=str(row.id),
                    entity_name="proposal",
                    summary=f"Organization proposal {outcome['status']} from a tool call"
                    + (f": {', '.join(names)}" if names else ""),
                    details={"accept": names, "kind": row.kind, "outcome": outcome},
                )
                await db.commit()
            except proposals.ProposalError as exc:
                await db.rollback()
                return f"Not decided: {exc} Nothing was changed."
            except Exception:
                await db.rollback()
                logger.warning("Organization proposal decision failed", exc_info=True)
                return "Error: the decision could not be recorded right now. Nothing was changed."
            return _dump({"proposal_id": str(row.id), **outcome})

    executor = CallableToolExecutor()
    executor.register(LIST_PROPOSALS_TOOL, _list)
    executor.register(DECIDE_PROPOSAL_TOOL, _decide)
    definitions = [
        ToolDefinition(
            name=LIST_PROPOSALS_TOOL,
            description="Admin: organization profile proposals awaiting review (Settings > Organization), newest first.",
            input_schema={
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": list(_STATUSES)},
                    "limit": {"type": "integer", "description": "1-200, default 50."},
                },
                "required": [],
            },
            source=_SOURCE,
            read_only=True,
        ),
        ToolDefinition(
            name=DECIDE_PROPOSAL_TOOL,
            description=(
                "Admin: accept a pending organization proposal's entries (field paths, or names of organizations "
                "to track) or reject it with accept []. Audited."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "proposal_id": {"type": "string"},
                    "accept": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Entries to accept; [] rejects the proposal.",
                    },
                },
                "required": ["proposal_id", "accept"],
            },
            source=_SOURCE,
            always_ask=True,
        ),
    ]
    return definitions, executor


__all__ = [
    "DECIDE_PROPOSAL_TOOL",
    "LIST_PROPOSALS_TOOL",
    "ORGANIZATION_PROPOSAL_REVIEW_TOOLS",
    "build_organization_proposal_review_tools",
]
