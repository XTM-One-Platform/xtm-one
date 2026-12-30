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

"""Which decisions a person can answer while agentic AI may not run (#7346).

The AI condition is asked per decision, never per route. An answer that only
records a person's choice is accepted: a work item no agent owns, and a
decision filed on a CTEM case, whose effect on the case is written by the
platform (``gate_answer.apply_answer``). An answer that starts or resumes an
agent is refused with the reason: a paused run, a tool approval, a flow whose
graph needs a model, any other work item an agent owns.

The owner agent of a case decision still has work to do with the answer: the
answer is kept on the item (``work_item_answer_consumers.AI_OFF``) and applied
once AI is back. That holds for the platform's own states only. A person whose
group switches AI off answers on a platform where agents run, so the case's
agent would start at once: their answer is refused, unless no agent owns the
item.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, NoReturn

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import agentic_gate


@dataclass(frozen=True, slots=True)
class AnswerBlock:
    """Why an answer that needs an agent is refused now."""

    #: ``ai_disabled`` or ``license_required`` (``agentic_gate.REFUSAL_CODES``).
    code: str
    #: The person's group switches AI off; the platform's own AI is on.
    by_group: bool = False

    def as_dict(self) -> dict[str, str]:
        """What the readers get: the code, and whose switch it is."""
        return {"code": self.code, "scope": "group" if self.by_group else "platform"}

    def refuse(self) -> NoReturn:
        """Raise the 403 every AI gate raises, its code in ``detail.code``."""
        if self.by_group:
            agentic_gate.refuse_ai_disabled_for_group()
        if self.code == agentic_gate.LICENSE_REQUIRED_CODE:
            agentic_gate.refuse_licence_required()
        agentic_gate.refuse_ai_disabled()


async def platform_refusal(db: AsyncSession) -> str | None:
    """Why no agent may run on this platform now (``agentic_gate.agentic_refusal``), or ``None``.

    The one read the decisions ask it through: whether an answer is refused,
    recorded and kept, or applied now never differ.
    """
    return await agentic_gate.agentic_refusal(db)


async def current_block(db: AsyncSession, user_id: object) -> AnswerBlock | None:
    """What stops an agent from running for *user_id* now, or ``None`` when AI is on for them."""
    code = await platform_refusal(db)
    if code is not None:
        return AnswerBlock(code)
    personal = (await agentic_gate.group_verdict(db, user_id)).refusal
    return AnswerBlock(personal, by_group=True) if personal is not None else None


def item_records_only(owner_agent_id: object, correlation_key: object, block: AnswerBlock) -> bool:
    """Whether answering this work item starts no agent under *block*. Pure."""
    if owner_agent_id is None:
        return True
    if block.by_group:
        return False
    from app.services.ctem.cases.decision_group_cards import is_group_key
    from app.services.ctem.cases.gate_answers import case_decision_key

    return is_group_key(correlation_key) or case_decision_key(correlation_key) is not None


async def _flow_needs_ai(db: AsyncSession, run: Any) -> bool:
    """Whether the graph this run executes (its own snapshot) needs a model, called flows included."""
    from app.services.flow_triggers import flow_requires_ai

    probe: Any = SimpleNamespace(id=run.flow_id, graph=run.graph)
    return await flow_requires_ai(db, probe)


async def blocked_sources(
    db: AsyncSession, sources: Iterable[tuple[str, uuid.UUID]], block: AnswerBlock
) -> set[tuple[str, uuid.UUID]]:
    """The decisions among *sources* (type, id) whose answer *block* refuses.

    A source that no longer exists is not blocked: the engine answers "not found".
    """
    by_type: dict[str, list[uuid.UUID]] = {}
    for kind, source_id in sources:
        by_type.setdefault(kind, []).append(source_id)
    blocked: set[tuple[str, uuid.UUID]] = {("run", source_id) for source_id in by_type.get("run", [])}
    if ids := by_type.get("flow_run"):
        from app.models.flow_run import FlowRun

        for run in (await db.execute(select(FlowRun).where(FlowRun.id.in_(ids)))).scalars().all():
            if block.code == agentic_gate.LICENSE_REQUIRED_CODE or await _flow_needs_ai(db, run):
                blocked.add(("flow_run", run.id))
    if ids := by_type.get("work_item"):
        from app.models.work_item import WorkItem

        rows = await db.execute(
            select(WorkItem.id, WorkItem.owner_agent_id, WorkItem.correlation_key).where(WorkItem.id.in_(ids))
        )
        for item_id, owner, key in rows.all():
            if not item_records_only(owner, key, block):
                blocked.add(("work_item", item_id))
    return blocked


async def answer_block(db: AsyncSession, source_type: str, source_id: uuid.UUID, user_id: object) -> AnswerBlock | None:
    """Why *user_id* cannot answer this decision now, or ``None`` when they can."""
    block = await current_block(db, user_id)
    if block is None:
        return None
    return block if await blocked_sources(db, [(source_type, source_id)], block) else None


async def refuse_if_blocked(db: AsyncSession, source_type: str, source_id: uuid.UUID, user_id: object) -> None:
    """Refuse (403, the reason in ``detail``) an answer that would start or resume an agent."""
    block = await answer_block(db, source_type, source_id, user_id)
    if block is not None:
        block.refuse()
