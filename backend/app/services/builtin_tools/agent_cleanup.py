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

"""The cleanup tools of the ``user_admin`` group: what an unwanted run left on any agent (#7124).

- ``list_agent_memory_entries`` / ``change_agent_memory_entries``: any agent's
  persistent memory, every user scope; retire, restore, delete by id;
- ``list_agent_work_items`` / ``delete_work_items``: any agent's work items and
  scheduled actions. Cancelling goes through ``complete_work_item`` and
  ``cancel_scheduled_work_item``, which reach the same rows for an administrator.

Who may act is ``fleet_oversight.administrator_writer``, asked at every call: an
active administrator, in a turn that carries an ``OversightTurn``. Every read of
another person's memory and every change leaves an audit row naming the
administrator, the acting agent, the run and the reason.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from app.services.memory_cleanup import MEMORY_ACTIONS, MEMORY_CHANGE_MAX_ENTRIES, MemoryAction
from app.tools.effects import Effects

if TYPE_CHECKING:
    from app.services.company_managed_writes import CompanyManagedWriter
    from app.services.fleet_oversight import OversightTurn

CLEANUP_REFUSAL = (
    "Refused: only an active administrator cleans up other agents, in the web chat or in a run that acts for them. "
    "Nothing was read or changed."
)
MAX_ITEMS = 100
_MAX_PAGE = 200
_CONTENT_CHARS = 2000

EFFECTS = {
    "change_agent_memory_entries": Effects.CHANGES,
    "delete_work_items": Effects.REMOVES,
}

Spec = tuple[str, str, dict[str, Any], list[str], Any]


def _json(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def _when(value: Any) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _page(limit: Any, offset: Any) -> tuple[int, int]:
    return max(1, min(int(limit or 50), _MAX_PAGE)), max(0, int(offset or 0))


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def cleanup_specs(turn: OversightTurn | None) -> list[Spec]:
    """``(name, description, properties, required, handler)`` of each tool, acting for *turn*."""

    async def _administrator(reason: str | None = None) -> CompanyManagedWriter | None:
        from app.services.fleet_oversight import administrator_writer

        return await administrator_writer(turn, reason=reason)

    async def _agent_and_person(db: Any, agent_id: str, administrator: CompanyManagedWriter) -> tuple[Any, Any]:
        from app.models.agent import Agent
        from app.models.user import User

        try:
            wanted = uuid.UUID(str(agent_id).strip())
        except ValueError:
            return None, None
        return await db.get(Agent, wanted), await db.get(User, administrator.administrator_id)

    async def _list_memory(
        agent_id: str,
        created_from: str = "",
        created_to: str = "",
        source: str = "",
        state: str = "",
        search: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        from sqlalchemy import func, select

        from app.core.database import async_session
        from app.models.agent_memory_entry import AgentMemoryEntry
        from app.services.fleet_oversight import oversight_details
        from app.services.memory_cleanup import audit_memory_read, memory_filters

        administrator = await _administrator()
        if administrator is None:
            return CLEANUP_REFUSAL
        if state and state not in ("current", "superseded"):
            return "Refused: state is current or superseded."
        try:
            start, end = _when(created_from), _when(created_to)
            size, skip = _page(limit, offset)
        except (TypeError, ValueError) as exc:
            return f"Refused: {exc}"
        async with async_session() as db:
            agent, person = await _agent_and_person(db, agent_id, administrator)
            if agent is None:
                return "Refused: no such agent."
            clauses = [
                AgentMemoryEntry.agent_id == agent.id,
                *memory_filters(
                    created_from=start, created_to=end, source=[source] if source else None, state=state, search=search
                ),
            ]
            total = await db.scalar(select(func.count(AgentMemoryEntry.id)).where(*clauses)) or 0
            rows = (
                (
                    await db.execute(
                        select(AgentMemoryEntry)
                        .where(*clauses)
                        .order_by(AgentMemoryEntry.created_at.desc(), AgentMemoryEntry.id)
                        .limit(size)
                        .offset(skip)
                    )
                )
                .scalars()
                .all()
            )
            entries = [
                {
                    "id": str(row.id),
                    "created_at": _iso(row.created_at),
                    "user_id": str(row.user_id) if row.user_id else None,
                    "memory_type": row.memory_type,
                    "source": row.source,
                    "subject_key": row.subject_key,
                    "superseded_at": _iso(row.superseded_at),
                    "superseded_by_id": str(row.superseded_by_id) if row.superseded_by_id else None,
                    "content": row.content[:_CONTENT_CHARS],
                    **({"content_chars": len(row.content)} if len(row.content) > _CONTENT_CHARS else {}),
                }
                for row in rows
            ]
            await audit_memory_read(
                db,
                user=person,
                agent=agent,
                count=len(entries),
                details=oversight_details(administrator, agent.user_id),
            )
            await db.commit()
        reached = skip + len(entries)
        return _json({"entries": entries, "total": total, "next_offset": reached if reached < total else None})

    async def _change_memory(
        agent_id: str, action: str, entry_ids: list[str], reason: str, dry_run: bool = True
    ) -> str:
        from app.core.database import async_session
        from app.services.fleet_oversight import oversight_details
        from app.services.memory_cleanup import change_memory_entries

        administrator = await _administrator(reason)
        if administrator is None:
            return CLEANUP_REFUSAL
        if action not in MEMORY_ACTIONS:
            return f"Refused: action is one of {', '.join(MEMORY_ACTIONS)}."
        if administrator.reason is None:
            return "Refused: a reason is required, kept in the audit log."
        if not entry_ids or len(entry_ids) > MEMORY_CHANGE_MAX_ENTRIES:
            return f"Refused: give 1 to {MEMORY_CHANGE_MAX_ENTRIES} entry_ids."
        async with async_session() as db:
            agent, person = await _agent_and_person(db, agent_id, administrator)
            if agent is None:
                return "Refused: no such agent."
            outcome = await change_memory_entries(
                db,
                agent=agent,
                action=cast(MemoryAction, action),
                entry_ids=entry_ids,
                user=person,
                dry_run=bool(dry_run),
                details=oversight_details(administrator, agent.user_id),
            )
            await db.commit()
        return _json(
            {
                "action": action,
                "dry_run": bool(dry_run),
                "changed": outcome.changed,
                "unchanged": outcome.unchanged,
                "retired_by_restore": outcome.retired_by_restore,
            }
        )

    async def _list_items(
        agent_id: str = "",
        user: str = "",
        scheduled: bool | None = None,
        status: str = "",
        created_from: str = "",
        created_to: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        from sqlalchemy import func, or_, select

        from app.core.database import async_session
        from app.models.work_item import WORK_ITEM_STATUSES, WorkItem
        from app.services.fleet_oversight import agent_items_clause
        from app.services.scheduled_work_items import scheduled_view

        administrator = await _administrator()
        if administrator is None:
            return CLEANUP_REFUSAL
        if status and status not in WORK_ITEM_STATUSES:
            return f"Refused: status is one of {', '.join(WORK_ITEM_STATUSES)}."
        clauses: list[Any] = [agent_items_clause()]
        try:
            size, skip = _page(limit, offset)
            if agent_id:
                wanted = uuid.UUID(str(agent_id).strip())
                clauses.append(or_(WorkItem.owner_agent_id == wanted, WorkItem.created_by_agent_id == wanted))
            start, end = _when(created_from), _when(created_to)
        except (TypeError, ValueError) as exc:
            return f"Refused: {exc}"
        if scheduled is not None:
            clauses.append(WorkItem.action_mode.is_not(None) if scheduled else WorkItem.action_mode.is_(None))
        if status:
            clauses.append(WorkItem.status == status)
        if start:
            clauses.append(WorkItem.created_at >= start)
        if end:
            clauses.append(WorkItem.created_at < end)
        async with async_session() as db:
            if user:
                from .user_admin import _resolve_users

                found, _missing = await _resolve_users(db, [user])
                if not found:
                    return "Refused: no such user."
                clauses.append(WorkItem.user_id == found[0].id)
            total = await db.scalar(select(func.count(WorkItem.id)).where(*clauses)) or 0
            rows = (
                (
                    await db.execute(
                        select(WorkItem)
                        .where(*clauses)
                        .order_by(WorkItem.created_at.desc(), WorkItem.id)
                        .limit(size)
                        .offset(skip)
                    )
                )
                .scalars()
                .all()
            )
            items = [
                {
                    "id": str(row.id),
                    "title": row.title,
                    "status": row.status,
                    "correlation_key": row.correlation_key,
                    "owner_agent_id": str(row.owner_agent_id) if row.owner_agent_id else None,
                    "created_by_agent_id": str(row.created_by_agent_id) if row.created_by_agent_id else None,
                    "user_id": str(row.user_id) if row.user_id else None,
                    "created_at": _iso(row.created_at),
                    "due_at": _iso(row.due_at),
                    "description": (row.description or "")[:300],
                    "scheduled": scheduled_view(row),
                }
                for row in rows
            ]
        reached = skip + len(items)
        return _json({"items": items, "total": total, "next_offset": reached if reached < total else None})

    async def _delete_items(work_item_ids: list[str], reason: str, dry_run: bool = True) -> str:
        from app.services.work_item import delete_work_item

        administrator = await _administrator(reason)
        if administrator is None:
            return CLEANUP_REFUSAL
        if administrator.reason is None:
            return "Refused: a reason is required, kept in the audit log."
        ids = list(dict.fromkeys(str(raw).strip() for raw in work_item_ids or ()))
        if not ids or len(ids) > MAX_ITEMS:
            return f"Refused: give 1 to {MAX_ITEMS} work_item_ids."
        deleted: list[str] = []
        unchanged: list[dict[str, str]] = []
        for item_id in ids:
            try:
                done = await delete_work_item(
                    item_id, user_id=str(administrator.administrator_id), writer=administrator, dry_run=bool(dry_run)
                )
            except ValueError as exc:
                # A scheduled action still waiting or running is cancelled, never deleted.
                unchanged.append({"id": item_id, "reason": str(exc)})
                continue
            if done:
                deleted.append(item_id)
            else:
                unchanged.append({"id": item_id, "reason": "no such work item"})
        return _json({"dry_run": bool(dry_run), "deleted": deleted, "unchanged": unchanged})

    ids = {"type": "array", "items": {"type": "string"}}
    dry = {"type": "boolean", "description": "Default true: writes nothing."}
    why = {"type": "string", "description": "Why, kept in the audit log."}
    window = {"created_from": {"type": "string"}, "created_to": {"type": "string"}}
    page = {"limit": {"type": "integer"}, "offset": {"type": "integer"}}
    return [
        (
            "list_agent_memory_entries",
            "Any agent's persistent memory entries, every user's scope, newest first, paged. Each read is audited.",
            {
                "agent_id": {"type": "string"},
                **window,
                "source": {"type": "string"},
                "state": {"type": "string", "enum": ["current", "superseded"]},
                "search": {"type": "string"},
                **page,
            },
            ["agent_id"],
            _list_memory,
        ),
        (
            "change_agent_memory_entries",
            "Retire, restore (undo a supersession or retirement; the current entry on the same subject is retired) or "
            "permanently delete 1 to 200 memory entries of any agent. Names each id left unchanged, and why.",
            {
                "agent_id": {"type": "string"},
                "action": {"type": "string", "enum": list(MEMORY_ACTIONS)},
                "entry_ids": ids,
                "reason": why,
                "dry_run": dry,
            },
            ["agent_id", "action", "entry_ids", "reason"],
            _change_memory,
        ),
        (
            "list_agent_work_items",
            "Work items and scheduled actions of any agent or person, newest first, paged. Cancel one with "
            "complete_work_item (status cancelled) or cancel_scheduled_work_item.",
            {
                "agent_id": {"type": "string", "description": "Owner or creator agent."},
                "user": {"type": "string", "description": "Its person, id or email."},
                "scheduled": {"type": "boolean", "description": "Only (or never) scheduled actions."},
                "status": {"type": "string"},
                **window,
                **page,
            },
            [],
            _list_items,
        ),
        (
            "delete_work_items",
            "Permanently delete 1 to 100 work items of any agent. A scheduled action still waiting is cancelled first, "
            "never deleted. Names each id left unchanged, and why.",
            {"work_item_ids": ids, "reason": why, "dry_run": dry},
            ["work_item_ids", "reason"],
            _delete_items,
        ),
    ]


__all__ = ["CLEANUP_REFUSAL", "EFFECTS", "cleanup_specs"]
