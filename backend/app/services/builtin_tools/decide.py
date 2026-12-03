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

"""``decide``: ask a decision model (CLM) typed questions, in one cheap call.

The ``decision`` built-in group gives an agent the decision model as a
sub-step of its own loop: instead of reasoning through a narrow, repeated
judgement (route this alert, rate its urgency, is it a refund request), it asks
the model ``choice``, ``score`` and ``predicate`` questions about a text or a
JSON object and gets probabilities back, in milliseconds and without
generating text. ``services/decision_calls.py`` reads the questions and writes
the answers, the same as ``POST /api/v1/decision-model/decide``.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition

DECIDE_TOOL = "decide"


def build_decide_tool(user_id: str | None) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The ``decide`` tool, asking on behalf of *user_id* (provider access is theirs)."""

    async def _decide(state: Any, questions: Any, model: str = "") -> str:
        from app.core.database import async_session
        from app.services.decision_calls import (
            DecisionRequestError,
            answers_json,
            parse_questions,
            run_decision,
        )
        from app.services.flow_classifier import ClassifierError

        # A state sent as JSON text is read as the object it holds.
        if isinstance(state, str) and state.strip()[:1] in ("{", "["):
            with contextlib.suppress(ValueError):
                state = json.loads(state)
        try:
            parsed = parse_questions(questions)
            # Its own session: the calls of one batch run concurrently.
            async with async_session() as session:
                result = await run_decision(
                    session,
                    state=state,
                    questions=parsed,
                    user_id=user_id,
                    model=model.strip() or None,
                    trace_name="decide_tool",
                )
        except (DecisionRequestError, ClassifierError) as exc:
            return f"Error: {exc}"
        return json.dumps(answers_json(result), ensure_ascii=False)

    executor = CallableToolExecutor()
    executor.register(DECIDE_TOOL, _decide)
    option = {
        "anyOf": [
            {"type": "string"},
            {
                "type": "object",
                "properties": {"value": {"type": "string"}, "description": {"type": "string"}},
                "required": ["value"],
            },
        ]
    }
    definition = ToolDefinition(
        name=DECIDE_TOOL,
        description=(
            "Ask the decision model closed questions about a text or JSON object, in one "
            "call, for a narrow judgement: choice (one of `choices`), score (a level of "
            "`levels`, lowest first) or predicate (probability a statement is true). "
            "Returns each answer with its probabilities and confidence; act on a low "
            "confidence with care."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "state": {
                    "description": "What to decide on: text, or a JSON object or array.",
                },
                "questions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "type": {"type": "string", "enum": ["choice", "score", "predicate"]},
                            "instructions": {"type": "string"},
                            "choices": {"type": "array", "items": option},
                            "levels": {"type": "array", "items": option},
                        },
                        "required": ["name", "type", "instructions"],
                    },
                },
                "model": {
                    "type": "string",
                    "description": "A decision model id; empty for the platform's.",
                    "default": "",
                },
            },
            "required": ["state", "questions"],
        },
        source="builtin",
    )
    return [definition], executor
