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

"""Retire, restore and delete chosen memory entries of an agent, each change audited (#7124).

The one implementation behind ``POST /agents/{id}/memory/change`` and the
administrator tools of the ``user_admin`` group. The caller decides who may act
and which entries they may reach (*scope*); this module decides what each entry
allows, names every entry it leaves unchanged and why, and writes one audit row
per changed entry. The audit never holds the content of an entry.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import or_, select

from app.models.agent_memory_entry import AgentMemoryEntry
from app.services.audit import log_audit
from app.services.persistent_memory import _lock_subject, _written_by

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.agent import Agent
    from app.models.user import User

MemoryAction = Literal["retire", "restore", "delete"]
MEMORY_ACTIONS: tuple[str, ...] = ("retire", "restore", "delete")
#: At most this many entries one call changes: the page cap of the list route.
MEMORY_CHANGE_MAX_ENTRIES = 200

_NOT_FOUND = "not an entry of this agent's memory"
_ALREADY_RETIRED = "already superseded or retired"
_ALREADY_CURRENT = "already current"
_SUBJECT_TAKEN = "another entry of this call is restored on the same subject"
_REPEATED = "named twice in this call"


@dataclass(slots=True)
class MemoryChange:
    """What a change did, or would do in a dry run."""

    #: The ids changed, in the order asked.
    changed: list[str] = field(default_factory=list)
    #: ``{id, reason}`` of each id left as it was.
    unchanged: list[dict[str, str]] = field(default_factory=list)
    #: ``{id, replaced_by}`` of the current entries a restore retired.
    retired_by_restore: list[dict[str, str]] = field(default_factory=list)


def memory_filters(
    *,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    source: Sequence[str] | None = None,
    state: str | None = None,
    search: str | None = None,
) -> list[Any]:
    """The WHERE clauses of a memory listing, the ones the route and the tool share."""
    clauses: list[Any] = []
    if created_from is not None:
        clauses.append(AgentMemoryEntry.created_at >= created_from)
    if created_to is not None:
        clauses.append(AgentMemoryEntry.created_at < created_to)
    if source:
        clauses.append(AgentMemoryEntry.source.in_(list(source)))
    if state == "current":
        clauses.append(AgentMemoryEntry.superseded_at.is_(None))
    elif state == "superseded":
        clauses.append(AgentMemoryEntry.superseded_at.is_not(None))
    words = (search or "").strip()
    if words:
        clauses.append(
            or_(
                AgentMemoryEntry.content.icontains(words, autoescape=True),
                AgentMemoryEntry.subject_key.icontains(words, autoescape=True),
            )
        )
    return clauses


async def audit_memory_read(
    db: AsyncSession,
    *,
    user: User,
    agent: Agent,
    count: int,
    details: Mapping[str, Any] | None = None,
    request: Request | None = None,
) -> bool:
    """One audit row when an administrator reads the memory of another person's agent; whether it wrote one."""
    if not user.is_admin or agent.user_id == user.id:
        return False
    await log_audit(
        db,
        user=user,
        action="read",
        entity_type="agent_memory",
        entity_id=agent.id,
        entity_name=agent.name,
        summary=f"Administrator read of {count} memory entries of agent '{agent.name}'",
        details={
            "tier": "administrator",
            "owner_user_id": str(agent.user_id) if agent.user_id else None,
            "count": count,
            **(details or {}),
        },
        request=request,
    )
    return True


async def _replaced_by_restore(db: AsyncSession, entry: AgentMemoryEntry) -> list[AgentMemoryEntry]:
    """The current entries on *entry*'s subject, in its user scope: what restoring it must retire."""
    if entry.subject_key is None:
        return []
    rows = await db.execute(
        select(AgentMemoryEntry)
        .where(
            AgentMemoryEntry.agent_id == entry.agent_id,
            _written_by(AgentMemoryEntry, entry.user_id),
            AgentMemoryEntry.subject_key == entry.subject_key,
            AgentMemoryEntry.superseded_at.is_(None),
            AgentMemoryEntry.id != entry.id,
        )
        .with_for_update()
    )
    return list(rows.scalars().all())


async def change_memory_entries(
    db: AsyncSession,
    *,
    agent: Agent,
    action: MemoryAction,
    entry_ids: Sequence[str],
    user: User,
    scope: Any = None,
    dry_run: bool = False,
    reason: str | None = None,
    details: Mapping[str, Any] | None = None,
    request: Request | None = None,
) -> MemoryChange:
    """Retire, restore or delete *entry_ids* of *agent*'s memory, in the caller's transaction.

    - ``retire`` keeps the entry, flagged superseded with no successor;
    - ``restore`` undoes a supersession or a retirement. An entry on a subject
      stays the only current one of its subject and user scope: the current ones
      are retired with it, pointing at it;
    - ``delete`` removes the entry for good, out of reach of a consolidation undo.

    *scope* is a WHERE clause narrowing what *user* reaches (``None``: every
    entry). An id out of it reads as unknown. *details* are added to each audit
    row. With *dry_run* nothing is written, no audit row either.
    """
    outcome = MemoryChange()
    parsed: list[tuple[str, uuid.UUID]] = []
    for raw in entry_ids:
        text = str(raw).strip()
        try:
            entry_id = uuid.UUID(text)
        except ValueError:
            outcome.unchanged.append({"id": text[:64], "reason": _NOT_FOUND})
            continue
        if any(entry_id == known for _, known in parsed):
            outcome.unchanged.append({"id": text, "reason": _REPEATED})
            continue
        parsed.append((text, entry_id))
    if not parsed:
        return outcome

    clauses = [AgentMemoryEntry.agent_id == agent.id, AgentMemoryEntry.id.in_([entry_id for _, entry_id in parsed])]
    if scope is not None:
        clauses.append(scope)
    query = select(AgentMemoryEntry).where(*clauses)
    if action == "restore":
        # The subjects first, in one order for every caller: the lock a state write takes (``persist_memory``).
        subjects = (
            await db.execute(
                select(AgentMemoryEntry.user_id, AgentMemoryEntry.subject_key)
                .where(*clauses, AgentMemoryEntry.subject_key.is_not(None))
                .distinct()
            )
        ).all()
        for user_scope, subject_key in sorted(subjects, key=lambda row: (str(row[0] or ""), str(row[1]))):
            await _lock_subject(db, str(agent.id), user_scope, str(subject_key))
    rows = await db.execute(query.order_by(AgentMemoryEntry.id).with_for_update())
    found = {row.id: row for row in rows.scalars().all()}

    audit = {
        "agent_id": str(agent.id),
        "owner_user_id": str(agent.user_id) if agent.user_id else None,
        **({"reason": reason.strip()[:500]} if reason and reason.strip() else {}),
        **(details or {}),
    }

    async def _record(entry: AgentMemoryEntry, verb: str, **more: Any) -> None:
        await log_audit(
            db,
            user=user,
            action=verb,
            entity_type="agent_memory",
            entity_id=entry.id,
            entity_name=f"Memory entry ({entry.memory_type})",
            summary=f"Memory entry of agent '{agent.name}': {verb}",
            details={**audit, "entry_user_id": str(entry.user_id) if entry.user_id else None, **more},
            request=request,
        )

    now = datetime.now(UTC)
    restored_subjects: set[tuple[uuid.UUID | None, str]] = set()
    for text, entry_id in parsed:
        entry = found.get(entry_id)
        if entry is None:
            outcome.unchanged.append({"id": text, "reason": _NOT_FOUND})
            continue
        if action == "delete":
            if not dry_run:
                from app.services.health.memory_history import purge_entry_consolidations

                await _record(entry, "delete")
                await db.delete(entry)
                await db.flush()
                await purge_entry_consolidations(db, entry_id)
            outcome.changed.append(str(entry_id))
            continue
        if action == "retire":
            if entry.superseded_at is not None:
                outcome.unchanged.append({"id": text, "reason": _ALREADY_RETIRED})
                continue
            if not dry_run:
                entry.superseded_at, entry.superseded_by_id = now, None
                await _record(entry, "retire")
            outcome.changed.append(str(entry_id))
            continue
        if entry.superseded_at is None:
            outcome.unchanged.append({"id": text, "reason": _ALREADY_CURRENT})
            continue
        if entry.subject_key is not None:
            subject = (entry.user_id, entry.subject_key)
            if subject in restored_subjects:
                outcome.unchanged.append({"id": text, "reason": _SUBJECT_TAKEN})
                continue
            restored_subjects.add(subject)
        replaced = await _replaced_by_restore(db, entry)
        if not dry_run:
            entry.superseded_at, entry.superseded_by_id = None, None
            for other in replaced:
                other.superseded_at, other.superseded_by_id = now, entry.id
                await _record(other, "retire", replaced_by=str(entry.id))
            await _record(entry, "restore")
        outcome.changed.append(str(entry_id))
        outcome.retired_by_restore += [{"id": str(other.id), "replaced_by": str(entry_id)} for other in replaced]
    if not dry_run:
        await db.flush()
    return outcome


__all__ = [
    "MEMORY_ACTIONS",
    "MEMORY_CHANGE_MAX_ENTRIES",
    "MemoryAction",
    "MemoryChange",
    "audit_memory_read",
    "change_memory_entries",
    "memory_filters",
]
