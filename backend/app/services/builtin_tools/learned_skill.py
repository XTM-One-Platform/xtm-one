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

"""``record_learned_lesson``: a built-in agent writes a durable lesson into its learned skill (#914).

Offered to every built-in agent in XTM One mode. The rules and the storage are
``services/builtin_learned_skill.py``'s: one section per topic, bounded, every
change a skill version naming the run, refused when an administrator froze
the skill. A change of the organization profile never goes here: an
administrator makes it in Settings > Organization, or through
``update_organization``.
"""

from __future__ import annotations

import json
import uuid

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

LEARNED_LESSON_TOOL = "record_learned_lesson"
_SOURCE = "builtin:learned_skill"


async def offers_learned_lesson_tool(*, is_builtin: bool, agent: object = None) -> bool:
    """Whether a turn or run of this agent is offered the tool (XTM One mode only).

    A built-in, or a home member of a CTEM fleet fork (provenance read from the
    fleet's ``forked_from``, never a tag or a group the owner can set): a fork
    keeps learning from its operators.
    """
    from app.core.config import settings
    from app.services.builtin_learned_skill import in_ctem_fleet

    if settings.is_copilot_like:
        return False
    if is_builtin:
        return True
    return agent is not None and await in_ctem_fleet(agent)


def build_learned_lesson_tool(
    *, agent_id: str, user_id: str | None, run_id: str | None = None
) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The lesson tool of built-in agent *agent_id*; versions name *run_id*."""
    # Per run (#6078): the cap refusals met, by lowered title, with the friction each recorded
    # (None outside a run), and whether a revise or remove made room since.
    refused: dict[str, str | None] = {}
    made_room = {"since_refusal": True}

    async def _note_cap_friction(refusal: str) -> str | None:
        from app.services import frictions

        scope = frictions.current_friction_scope()
        if scope is None:
            # No run bound: the background path (a no-op without a scope) keeps the old behaviour.
            frictions.note_friction("tool_error", LEARNED_LESSON_TOOL, refusal)
            return None
        try:
            row, _ = await frictions.record_friction(
                scope, kind="tool_error", tool=LEARNED_LESSON_TOOL, evidence=refusal
            )
            return str(row.get("id") or "") or None
        except Exception:
            logger.warning("Learned lesson cap friction not recorded", exc_info=True)
            return None

    async def _dispose_cap_friction(key: str) -> None:
        friction_id = refused.pop(key, None)
        if not friction_id:
            return
        from app.services.frictions import dispose_recorded_friction

        try:
            await dispose_recorded_friction(
                friction_id, friction_class="procedure", ref="lesson written after consolidation"
            )
        except Exception:
            logger.warning("Learned lesson cap friction not disposed", exc_info=True)

    async def _record(title: str = "", text: str = "", mode: str = "append", scope: str = "agent") -> str:
        from app.core.database import async_session
        from app.models.agent import Agent
        from app.services import builtin_learned_skill as learned

        try:
            agent_uuid = uuid.UUID(str(agent_id))
            author = uuid.UUID(str(user_id)) if user_id else None
        except ValueError:
            return "Refused: no agent to record the lesson for."
        key = " ".join(str(title or "").split()).strip("# ").lower()
        effective_mode = mode or "append"
        # Only the agent's own skill is consolidated: a refused decision never asks for room (#6718).
        own_skill = (scope or "agent") != "organization"
        if own_skill and effective_mode == "append" and key in refused and not made_room["since_refusal"]:
            # A shorter retry of the refused lesson fails again: room comes first (#6078).
            return (
                f"Refused: consolidate first. The lesson {title!r} was refused at the size limit and no "
                "revise or remove has made room since: call record_learned_lesson with mode revise on the "
                "largest section the refusal named (or mode remove on an obsolete one), then this lesson "
                "again. Nothing was written."
            )
        try:
            async with async_session() as db:
                agent = await db.get(Agent, agent_uuid)
                if agent is None or not await learned.keeps_learned_skill(db, agent):
                    return "Refused: only a built-in or a CTEM fleet member keeps a learned skill."
                outcome = await learned.record_lesson(
                    db,
                    agent,
                    title=title,
                    text=text,
                    mode=mode or "append",
                    run_id=run_id,
                    author_id=author,
                    scope=scope or "agent",
                )
                await db.commit()
        except learned.LessonError as exc:
            refusal = f"Refused: {exc}. Nothing was written."
            if isinstance(exc, learned.LessonCapError):
                # A full skill loses every later lesson: leave it on the run's
                # frictions so the owner sees it, not only in the run's text (#2697).
                # It stays open unless a later write of this run writes the same title (#6078).
                # A decision's stays open whatever the run writes next: room is an administrator's (#6718).
                friction_id = await _note_cap_friction(refusal)
                if not own_skill:
                    return refusal
                if key not in refused or friction_id:
                    refused[key] = friction_id
                made_room["since_refusal"] = False
            return refusal
        except Exception:
            logger.warning("Learned lesson write failed", exc_info=True)
            return "Error: the lesson could not be written right now. Say so; nothing was written."
        if own_skill and outcome.get("changed") and effective_mode in {"revise", "remove"}:
            made_room["since_refusal"] = True
        if own_skill and outcome.get("changed") and effective_mode != "remove" and key in refused:
            await _dispose_cap_friction(key)
        return json.dumps(outcome, ensure_ascii=False)

    executor = CallableToolExecutor()
    executor.register(LEARNED_LESSON_TOOL, _record)
    definition = ToolDefinition(
        name=LEARNED_LESSON_TOOL,
        effects=Effects.ASKS,
        description=(
            "Write a durable lesson for this organization into your learned skill (an asset owner, a false "
            "positive pattern, a routing rule). Versioned with this run. Profile changes: propose them instead. "
            "A refusal says what to do. Never shorten or drop a person's decision to make room."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Section title, one topic."},
                "text": {"type": "string", "description": "At most 1500 characters, 6000 for organization."},
                "mode": {"type": "string", "enum": ["append", "revise", "remove"]},
                "scope": {
                    "type": "string",
                    "enum": ["agent", "organization"],
                    "description": "organization (CTEM): a person's standing decision every CTEM agent reads.",
                },
            },
            "required": ["title"],
        },
        source=_SOURCE,
        priority=0,
    )
    return [definition], executor
