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

"""A decision call from outside the platform's own nodes: the ``decide`` tool and API.

The ``decide`` built-in tool (an agent asking a decision model a few typed
questions in one cheap call) and ``POST /api/v1/decision-model/decide`` (a
script, a client, a custom tool with an API key) take the same untrusted
request and give the same answer, so both go through this module:

* :func:`parse_questions` reads the questions (``choice`` with its ``choices``,
  ``score`` with its ``levels`` from lowest to highest, ``predicate``), each
  option a string or ``{"value", "description"}``;
* :func:`run_decision` checks the state, picks the model (the caller's, else
  the platform Decision Model) and asks ``flow_classifier.decide_questions``;
* :func:`answers_json` writes the answers as plain JSON::

    {"model": "...", "answers": {
       "department": {"type": "choice", "choice": "billing", "confidence": 0.93,
                      "probabilities": {"billing": 0.95, ...}},
       "urgency":    {"type": "score", "score": 1.4, "level": "medium",
                      "confidence": 0.55, "probabilities": {...}},
       "refund":     {"type": "predicate", "probability": 0.82},
       "other":      {"type": "choice", "refused": true}}}
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any

from app.llm.decisions import (MAX_CHOICES, MAX_QUESTIONS, MAX_SCORE_LEVELS,
                               QUESTION_CHOICE, QUESTION_PREDICATE,
                               QUESTION_SCORE, QUESTION_TYPES,
                               DecisionQuestion, DecisionResult, DecisionState)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: A question's name is the key its answer comes back under.
_MAX_NAME_CHARS = 64
_OPTIONS_KEY = {QUESTION_CHOICE: "choices", QUESTION_SCORE: "levels"}


class DecisionRequestError(ValueError):
    """The request cannot be asked; the message says why, in the caller's terms."""


def _option(item: Any, where: str) -> tuple[str, str]:
    from app.services.flow_classifier import MAX_LABEL_DESCRIPTION_CHARS

    if isinstance(item, str):
        value, description = item, ""
    elif isinstance(item, dict):
        value = item.get("value", item.get("label"))
        description = item.get("description") or ""
    else:
        raise DecisionRequestError(f"{where}: each option is a string or {{value, description}}.")
    if not isinstance(value, str) or not value.strip():
        raise DecisionRequestError(f"{where}: an option needs a value.")
    if not isinstance(description, str) or len(description) > MAX_LABEL_DESCRIPTION_CHARS:
        raise DecisionRequestError(
            f"{where}: an option description is text of at most {MAX_LABEL_DESCRIPTION_CHARS} characters."
        )
    return value.strip(), description.strip()


def parse_questions(raw: Any) -> list[DecisionQuestion]:
    """The typed questions of an untrusted request, or a :class:`DecisionRequestError`."""
    from app.services.flow_classifier import MAX_INSTRUCTIONS_CHARS

    if not isinstance(raw, list) or not raw:
        raise DecisionRequestError("questions is a non-empty list of questions.")
    if len(raw) > MAX_QUESTIONS:
        raise DecisionRequestError(f"A decision asks at most {MAX_QUESTIONS} questions.")
    questions: list[DecisionQuestion] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        where = f"questions[{index}]"
        if not isinstance(item, dict):
            raise DecisionRequestError(f"{where} is an object.")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > _MAX_NAME_CHARS:
            raise DecisionRequestError(f"{where}.name is text of 1 to {_MAX_NAME_CHARS} characters.")
        name = name.strip()
        if name in seen:
            raise DecisionRequestError(f"Question `{name}` is asked twice.")
        seen.add(name)
        kind = item.get("type")
        if kind not in QUESTION_TYPES:
            raise DecisionRequestError(f"Question `{name}`: type is one of {', '.join(QUESTION_TYPES)}.")
        instructions = item.get("instructions")
        if not isinstance(instructions, str) or not instructions.strip():
            raise DecisionRequestError(f"Question `{name}` needs instructions: what to decide.")
        options: tuple[tuple[str, str], ...] = ()
        if kind != QUESTION_PREDICATE:
            key = _OPTIONS_KEY[kind]
            items = item.get(key)
            if not isinstance(items, list):
                raise DecisionRequestError(f"Question `{name}`: a {kind} lists its {key}.")
            options = tuple(_option(o, f"Question `{name}`") for o in items)
            values = [value for value, _ in options]
            if len(set(values)) != len(values):
                raise DecisionRequestError(f"Question `{name}`: every option needs a value of its own.")
            low, high = (2, MAX_CHOICES) if kind == QUESTION_CHOICE else (2, MAX_SCORE_LEVELS)
            if not low <= len(values) <= high:
                raise DecisionRequestError(f"Question `{name}`: a {kind} takes {low} to {high} {key}.")
        questions.append(
            DecisionQuestion(
                name=name,
                type=kind,
                instructions=instructions.strip()[:MAX_INSTRUCTIONS_CHARS],
                options=options,
            )
        )
    return questions


def _checked_state(state: Any) -> DecisionState:
    from app.services.flow_classifier import MAX_STATE_CHARS

    if isinstance(state, str):
        if not state.strip():
            raise DecisionRequestError("state is empty: there is nothing to decide on.")
        if len(state) > MAX_STATE_CHARS:
            raise DecisionRequestError(f"state is over {MAX_STATE_CHARS} characters.")
        return state
    if isinstance(state, (dict, list)):
        if not state:
            raise DecisionRequestError("state is empty: there is nothing to decide on.")
        if len(json.dumps(state, separators=(",", ":"), ensure_ascii=False)) > MAX_STATE_CHARS:
            raise DecisionRequestError(f"state is over {MAX_STATE_CHARS} characters as compact JSON.")
        return state
    raise DecisionRequestError("state is text, or a JSON object or array.")


async def run_decision(
    db: AsyncSession,
    *,
    state: Any,
    questions: list[DecisionQuestion],
    user_id: str | None,
    model: str | None = None,
    provider_id: uuid.UUID | None = None,
    trace_name: str = "decision",
) -> DecisionResult:
    """Ask *questions* about *state* on the caller's model, else the platform's.

    Raises :class:`DecisionRequestError` for a request that cannot be asked and
    ``flow_classifier.ClassifierError`` when no decision came back.
    """
    from app.services.flow_classifier import decide_questions
    from app.services.flow_llm import decision_model

    checked = _checked_state(state)
    if not model:
        model, provider_id = await decision_model(db)
    if not model:
        raise DecisionRequestError(
            "No decision model is set: an administrator sets the Decision Model in "
            "Settings > AI and models > Models, or the request names a model."
        )
    return await decide_questions(
        db,
        provider_id=provider_id,
        model=model,
        state=checked,
        questions=questions,
        user_id=user_id,
        trace_name=trace_name,
    )


def answers_json(result: DecisionResult) -> dict[str, Any]:
    """The answers as plain JSON, each with only the fields its type carries."""
    answers: dict[str, Any] = {}
    for name, answer in result.answers.items():
        item: dict[str, Any] = {"type": answer.type}
        if answer.refused:
            item["refused"] = True
        elif answer.type == QUESTION_PREDICATE:
            item["probability"] = round(answer.probability or 0.0, 4)
        else:
            if answer.type == QUESTION_SCORE:
                item["score"] = round(answer.score or 0.0, 4)
                item["level"] = answer.level
            else:
                item["choice"] = answer.choice
            item["confidence"] = round(answer.confidence or 0.0, 4)
            item["probabilities"] = {k: round(v, 4) for k, v in answer.probabilities.items()}
        answers[name] = item
    return {"model": result.model, "answers": answers}
