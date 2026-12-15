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

"""``POST /api/v1/decision-model/decide``: ask the decision model typed questions.

The REST face of ``services/decision_calls.py``, the same request and answer as
the ``decide`` built-in tool: a script, a client or a custom tool with an API key
asks ``choice``, ``score`` and ``predicate`` questions about a text or a JSON
object, on the caller's own decision model or the platform's, within the
providers the caller may use. Not ``/api/v1/decisions``, which holds the human
decisions (cards, delegations).
"""

from __future__ import annotations

from typing import Any

from app.api.deps import get_current_user, require_agentic_ai
from app.api.v1.helpers import parse_uuid
from app.core.database import get_db
from app.models.user import User
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


class DecideRequest(BaseModel):
    #: What to decide on: text, or a JSON object or array.
    state: str | dict[str, Any] | list[Any]
    #: ``[{name, type: choice|score|predicate, instructions, choices|levels}]``.
    questions: list[Any] = Field(min_length=1)
    #: A decision model id; none for the platform's Decision Model.
    model: str | None = None
    #: The provider config serving *model*; none lets the platform find it.
    provider_id: str | None = None


@router.post("/decide")
async def decide(
    body: DecideRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
) -> dict[str, Any]:
    """Ask the questions; 422 for a request that cannot be asked, 502 when no decision came back."""
    from app.services.decision_calls import (DecisionRequestError,
                                             answers_json, parse_questions,
                                             run_decision)
    from app.services.flow_classifier import ClassifierError

    provider_id = parse_uuid(body.provider_id, label="provider_id") if body.provider_id else None
    try:
        questions = parse_questions(body.questions)
        result = await run_decision(
            db,
            state=body.state,
            questions=questions,
            user_id=str(user.id),
            model=(body.model or "").strip() or None,
            provider_id=provider_id,
            trace_name="decide_api",
        )
    except DecisionRequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ClassifierError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return answers_json(result)
