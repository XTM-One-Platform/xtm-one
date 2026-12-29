# SPDX-License-Identifier: Apache-2.0

"""Chat about a case (#4629): a conversation bound to a CTEM case, with the agent that runs it.

The case page's "Chat" button opens a conversation with the orchestrator of the
fleet that owns the case (``ctem_case_routing.owner_view``), bound to the case by
``Conversation.ctem_case_id`` - the twin of the studios' bindings
(``fleet_studio``, ``dashboard_studio``). Two reads:

- :func:`chat_target` - who the chat opens with for the CALLING user, or the
  reason it cannot (no owning fleet, no orchestrator, an agent the user may not
  chat with). The page draws the button from it; the start route refuses on it.
- :func:`load_case_chat_context` - per turn, the case as the calling user sees it
  now (their own view of its issues), or ``None`` when they no longer see it: the
  conversation then goes on as an ordinary chat and the agent never learns the
  case from a binding the user can no longer follow.

Routing only: what the CTEM tools do with the case is their own contract
(invariant 16). The block names the case and its state and points at
``get_ctem_case``; it never pastes the issues.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: The chat adds no tool: the case tools are the owning agent's own.
CASE_CHAT_TOOL_IDS: tuple[str, ...] = ()

#: Why no chat can open, as the page maps it to a translated reason.
NO_OWNER = "no_owner"
NO_ORCHESTRATOR = "no_orchestrator"
AGENT_UNAVAILABLE = "agent_unavailable"
CHAT_DISABLED = "chat_disabled"
REASONS: tuple[str, ...] = (NO_OWNER, NO_ORCHESTRATOR, AGENT_UNAVAILABLE, CHAT_DISABLED)


@dataclass(frozen=True, slots=True)
class CaseChatTarget:
    """Who a chat about a case opens with, or why none can open."""

    fleet_id: str | None
    fleet_name: str | None
    agent_id: str | None = None
    agent_name: str | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": self.reason is None,
            "reason": self.reason,
            "fleet_id": self.fleet_id,
            "fleet_name": self.fleet_name,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
        }


async def chat_target(db: AsyncSession, user: Any, owner: dict[str, Any] | None) -> CaseChatTarget:
    """The agent a chat about the case opens with for *user*, from the case's *owner* view.

    *owner* is ``ctem_case_routing.owner_view``: ``{slug, name, active, fleet_id}``.
    A fleet that is not active owns nothing; its orchestrator must be enabled,
    visible to *user* as themselves and open to chat.
    """
    from app.api.v1.helpers import get_user_group_ids, user_visible_filter
    from app.models.agent import Agent
    from app.models.fleet import Fleet

    fleet_id = (owner or {}).get("fleet_id")
    fleet_name = (owner or {}).get("name")
    if not owner or not owner.get("active") or not fleet_id:
        return CaseChatTarget(fleet_id=fleet_id, fleet_name=fleet_name, reason=NO_OWNER)
    try:
        fleet_uuid = uuid.UUID(str(fleet_id))
    except ValueError:
        return CaseChatTarget(fleet_id=None, fleet_name=fleet_name, reason=NO_OWNER)
    orchestrator_id = (
        await db.execute(
            select(Fleet.orchestrator_agent_id).where(Fleet.id == fleet_uuid, Fleet.is_archived.is_(False))
        )
    ).scalar()
    if orchestrator_id is None:
        return CaseChatTarget(fleet_id=str(fleet_uuid), fleet_name=fleet_name, reason=NO_ORCHESTRATOR)
    group_ids = await get_user_group_ids(db, user.id)
    agent = (
        await db.execute(
            select(Agent.id, Agent.name, Agent.disable_chat).where(
                Agent.id == orchestrator_id,
                Agent.enabled.is_(True),
                user_visible_filter(Agent, user.id, group_ids),
            )
        )
    ).first()
    if agent is None:
        return CaseChatTarget(fleet_id=str(fleet_uuid), fleet_name=fleet_name, reason=AGENT_UNAVAILABLE)
    if agent.disable_chat:
        return CaseChatTarget(
            fleet_id=str(fleet_uuid), fleet_name=fleet_name, agent_name=agent.name, reason=CHAT_DISABLED
        )
    return CaseChatTarget(
        fleet_id=str(fleet_uuid), fleet_name=fleet_name, agent_id=str(agent.id), agent_name=agent.name
    )


@dataclass(frozen=True, slots=True)
class CaseChatContext:
    """The case a conversation is bound to, as the calling user sees it this turn."""

    case_id: uuid.UUID
    case: dict[str, Any]
    tool_ids: tuple[str, ...] = CASE_CHAT_TOOL_IDS

    def prompt(self) -> str:
        return format_case_chat_prompt(self)


async def load_case_chat_context(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    case_id: uuid.UUID | None,
) -> CaseChatContext | None:
    """Resolve a conversation's case binding for one turn, or ``None``.

    ``None`` when there is no binding, when the case is gone, or when *user_id*
    no longer sees any of its issues (the case page's own 404 rule, a demo copy
    read by administrators alone). Never raises: a failed read is a plain chat.
    """
    if case_id is None:
        return None
    from app.models.user import User
    from app.services.ctem.cases import cases_store as store
    from app.services.ctem.core.verticals import normalize_vertical
    from app.services.ctem.reporting import cases_view as view_of
    from app.services.organizations import get_primary

    try:
        user = await db.get(User, user_id)
        primary = await get_primary(db)
        if user is None or primary is None:
            return None
        found = await store.get_case(db, case_id, organization_id=primary.id)
        if found is None:
            return None
        case, rows, events = found
        if bool(getattr(case, "demo", False)) and not bool(getattr(user, "is_admin", False)):
            return None
        vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
        members = [f"{r.source}:{r.external_id}" for r in rows]
        view = await view_of.viewer_view(db, str(user_id), vertical, members=members)
        rendered = view_of.hydrate(case, rows, events, view)
    except Exception:  # fail open to a plain chat, like the studio bindings
        return None
    if rendered is None:
        return None
    return CaseChatContext(case_id=case_id, case=rendered)


def _line(label: str, value: Any) -> str | None:
    if value is None or value == "":
        return None
    return f"- {label}: {value}"


def format_case_chat_prompt(ctx: CaseChatContext) -> str:
    """The system-prompt block of a case turn: which case, its state, where to read the rest."""
    case = ctx.case
    title = str(case.get("title") or "").strip() or str(ctx.case_id)
    lines = [
        "\n[CTEM case]",
        (
            f'The user opened this chat from the page of the CTEM case "{title}" (case_id: {ctx.case_id}) '
            "to talk about it or act on it. Every question is about THIS case unless they say otherwise; "
            "never ask which case. Read it with get_ctem_case first, then answer or act as the user."
        ),
        (
            "Answer in this chat turn yourself: the user is reading the answer as it streams. Never start a "
            "background task, a sub-agent task or a work item to answer a question about the case."
        ),
    ]
    for line in (
        _line("State", case.get("state")),
        _line("Priority", case.get("priority")),
        _line("Severity", case.get("severity")),
        _line("Due", case.get("due_at") or case.get("sla_due_at")),
        _line("Open issues the user sees", case.get("open_issue_count")),
        _line("Assets", case.get("asset_count")),
        _line("Last change", case.get("updated_at")),
    ):
        if line:
            lines.append(line)
    return "\n".join(lines)


__all__ = [
    "AGENT_UNAVAILABLE",
    "CASE_CHAT_TOOL_IDS",
    "CHAT_DISABLED",
    "NO_ORCHESTRATOR",
    "NO_OWNER",
    "REASONS",
    "CaseChatContext",
    "CaseChatTarget",
    "chat_target",
    "format_case_chat_prompt",
    "load_case_chat_context",
]
