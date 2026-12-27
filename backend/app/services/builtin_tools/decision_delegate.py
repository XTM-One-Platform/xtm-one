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

"""``answer_decision_as_delegate``: an agent answers a decision an administrator delegated to it (#2878).

Offered only to an agent that holds an active decision delegation
(``services/decision_delegation.py``), so no other agent carries its schema.
The answer goes through the path a click takes, as the delegating
administrator, and is stamped and audited as the agent's.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.utils import format_exception_message
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

logger = logging.getLogger(__name__)

DELEGATE_TOOL = "answer_decision_as_delegate"
_SOURCE = "builtin:coordination"


def build_decision_delegate_tools(agent_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The delegated answer tool of *agent_id*; every call re-checks the delegation."""

    async def _answer(decision_id: str, option: str, text: str = "") -> str:
        from fastapi import HTTPException

        from app.core.database import async_session
        from app.services import decision_delegation as delegation

        try:
            async with async_session() as db:
                result = await delegation.answer_as_delegate(
                    db, agent_id=agent_id, raw_id=decision_id, option=option, text=text or None
                )
        except delegation.DelegationError as exc:
            return f"Error: {exc}. Nothing was answered."
        except HTTPException as exc:
            return f"Error: {exc.detail}. Nothing was answered."
        except Exception as exc:
            logger.error("answer_decision_as_delegate failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the decision could not be answered. Nothing was answered."
        return f"Answered {decision_id} with {option}: {result.get('answered_by')}."

    executor = CallableToolExecutor()
    executor.register(DELEGATE_TOOL, _answer)
    definitions = [
        ToolDefinition(
            name=DELEGATE_TOOL,
            effects=Effects.ASKS,
            description=(
                "Answer a waiting decision (its id, e.g. work_item:UUID or run:UUID) with one of its option keys, "
                "as the administrator whose delegation covers it. Only when that person agreed."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "decision_id": {"type": "string"},
                    "option": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["decision_id", "option"],
            },
            source=_SOURCE,
            priority=0,
        )
    ]
    return definitions, executor


async def holds_delegation(_db: Any, agent_id: Any) -> bool:
    """Whether *agent_id* holds an active decision delegation: the tool is offered only then.

    Read on a session of its own, so a failed read never aborts the caller's transaction.
    """
    from app.core.database import async_session
    from app.services.decision_delegation import list_delegations

    try:
        async with async_session() as db:
            return bool(await list_delegations(db, delegate_agent_id=agent_id))
    except Exception as exc:
        logger.warning("decision delegation read failed: %s", format_exception_message(exc))
        return False


__all__ = ["DELEGATE_TOOL", "build_decision_delegate_tools", "holds_delegation"]
