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

"""Decision agents: an agent whose every turn is one choice question to a decision model.

An agent whose ``llm_model_source`` is ``"decision"`` never chats and holds no
tools: each turn hands its input to a decision model (CLM, the models of
Settings > AI and models > Models) with the agent's persona as the question
and the labels of ``config["decision"]`` as the choices, and answers the
decision alone, as JSON::

    {"decision": "<label>", "confidence": 0.93, "probabilities": {...}}

A confidence under the agent's floor answers ``"uncertain"`` (the label the
model picked stays in ``model_choice``), so a caller routes what the model is
unsure of to an agent or a person rather than acting on it. The answer costs a
classifier call, not an LLM loop: a fleet consults it as a cheap, repeatable
gate, an OpenCTI playbook step calls it as a filter in front of the agents that
do the work.

``config["decision"]``::

    {"choices": [{"label": "still_malicious", "description": "..."}, ...],
     "confidence_floor": 0.8,          # optional, 0..1, default 0 (none)
     "model": "typesafe/jev-1.13",     # optional, default the platform's
     "provider_id": "<config uuid>",   # optional, with model
     "output": "bundle_label",         # optional, default "json"
     "label_prefix": "decay-",         # bundle_label: optional
     "label_types": ["indicator"]}     # bundle_label: optional

``output: "bundle_label"`` is the answer an OpenCTI playbook's "Transform with
AI agent" step reads: the input carries a STIX bundle, and the answer is that
bundle unchanged but for the label ``<label_prefix><decision>`` (``uncertain``
included) added to the ``labels`` of the objects of ``label_types``, or with
none named, of the bundle's first object (the playbook's base element: OpenCTI
starts a playbook bundle with it). The playbook's next "Match knowledge" step
routes on that label, so the decision costs no LLM loop and the bundle is never
rewritten by a model.

Every path that runs an agent turn through ``run_agent_chat`` (chat, consult
and handover, the intents of the connected platforms, A2A, channels, the API)
answers this way; an assignment run refuses the agent instead of putting it in
an LLM loop it has no model for.
"""

from __future__ import annotations

import json
import logging
import math
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The key of ``Agent.config`` a decision agent reads.
DECISION_CONFIG_KEY = "decision"
#: The answer when the model is less sure than the agent's floor.
UNCERTAIN = "uncertain"
#: Served decision models cap a choice below the APIs' limit without saying so
#: (Ollama: 26 for every model, ``tev1:4b``: 24); ``act_on_page`` keeps its
#: questions to 16 for the same reason.
MAX_DECISION_CHOICES = 16
MIN_DECISION_CHOICES = 2
#: A label is the value callers branch on: short, no spaces, stable in JSON.
_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: Error code of the ``error_out`` envelope when no decision came back.
DECISION_FAILED_CODE = "decision_failed"
#: Why an assignment run of a decision agent is refused.
DECISION_AGENT_RUNS_NO_ASSIGNMENT = (
    "A decision agent answers one choice question per turn and runs no assignment: "
    "consult it from another agent, or call it from a playbook or a chat."
)
#: The answer modes of ``config.decision.output``.
OUTPUT_JSON = "json"
OUTPUT_BUNDLE_LABEL = "bundle_label"
_OUTPUTS = (OUTPUT_JSON, OUTPUT_BUNDLE_LABEL)
_LABEL_PREFIX_RE = re.compile(r"^[A-Za-z0-9_.:-]{0,32}$")
_STIX_TYPE_RE = re.compile(r"^[a-z0-9-]{1,64}$")
MAX_LABEL_TYPES = 20
#: The question asked when the persona is empty.
_DEFAULT_QUESTION = "Pick the label that best describes the input."


class DecisionConfigError(ValueError):
    """``config["decision"]`` cannot drive a decision agent; the message says why."""


@dataclass(frozen=True)
class DecisionConfig:
    choices: dict[str, str]
    confidence_floor: float
    model: str | None
    provider_id: uuid.UUID | None
    output: str = OUTPUT_JSON
    label_prefix: str = ""
    label_types: tuple[str, ...] = ()


@dataclass(frozen=True)
class DecisionTurn:
    """One decision agent turn: the answer text, and whether it is an error.

    ``model_called`` says whether the decision model was asked at all: a turn
    refused before it (no labels, no model, empty input) did no billable work.
    """

    content: str
    error: bool
    model_called: bool


def _floor(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DecisionConfigError("decision.confidence_floor must be a number between 0 and 1.")
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        raise DecisionConfigError("decision.confidence_floor must be a number between 0 and 1.")
    return number


def parse_decision_config(config: Any) -> DecisionConfig:
    """The decision settings of an agent's ``config``, or a :class:`DecisionConfigError`."""
    from app.services.flow_classifier import MAX_LABEL_DESCRIPTION_CHARS

    raw = (config or {}).get(DECISION_CONFIG_KEY) if isinstance(config, dict) else None
    if not isinstance(raw, dict):
        raise DecisionConfigError(
            "A decision agent needs config.decision.choices: the labels it decides between "
            f"({MIN_DECISION_CHOICES} to {MAX_DECISION_CHOICES}), each with a description."
        )
    items = raw.get("choices")
    if not isinstance(items, list):
        raise DecisionConfigError(
            'decision.choices must be a list of {"label": ..., "description": ...} objects.'
        )
    choices: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            raise DecisionConfigError(
                'Each decision choice is a {"label": ..., "description": ...} object.'
            )
        label = item.get("label")
        description = item.get("description") or ""
        if not isinstance(label, str) or not _LABEL_RE.match(label):
            raise DecisionConfigError(
                f"Decision label {label!r} is not valid: 1 to 64 letters, digits, '_', "
                "'-' or '.', starting with a letter or a digit."
            )
        if label.lower() == UNCERTAIN:
            raise DecisionConfigError(
                f"'{UNCERTAIN}' is the answer under the confidence floor: give the label another name."
            )
        if label in choices:
            raise DecisionConfigError(f"Decision label '{label}' is declared twice.")
        if not isinstance(description, str):
            raise DecisionConfigError(f"The description of decision label '{label}' must be text.")
        if len(description) > MAX_LABEL_DESCRIPTION_CHARS:
            raise DecisionConfigError(
                f"The description of decision label '{label}' is over "
                f"{MAX_LABEL_DESCRIPTION_CHARS} characters."
            )
        choices[label] = description.strip()
    if not MIN_DECISION_CHOICES <= len(choices) <= MAX_DECISION_CHOICES:
        raise DecisionConfigError(
            f"A decision agent decides between {MIN_DECISION_CHOICES} and "
            f"{MAX_DECISION_CHOICES} labels; {len(choices)} declared."
        )
    model = raw.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise DecisionConfigError("decision.model must be a model id, or left out for the platform's.")
    provider_raw = raw.get("provider_id")
    provider_id: uuid.UUID | None = None
    if provider_raw not in (None, ""):
        if not model:
            raise DecisionConfigError("decision.provider_id names the provider of decision.model: set both.")
        try:
            provider_id = uuid.UUID(str(provider_raw))
        except ValueError:
            raise DecisionConfigError("decision.provider_id is not a provider config id.") from None
    output = raw.get("output") or OUTPUT_JSON
    if output not in _OUTPUTS:
        raise DecisionConfigError(
            f"decision.output must be one of {', '.join(_OUTPUTS)}; got {output!r}."
        )
    if output != OUTPUT_BUNDLE_LABEL:
        # The label settings only mean something on a bundle: kept as stored,
        # never read, so a value left behind by a mode switch blocks nothing.
        return DecisionConfig(
            choices=choices,
            confidence_floor=_floor(raw.get("confidence_floor")),
            model=model.strip() if isinstance(model, str) else None,
            provider_id=provider_id,
        )
    prefix = raw.get("label_prefix") or ""
    if not isinstance(prefix, str) or not _LABEL_PREFIX_RE.match(prefix):
        raise DecisionConfigError(
            "decision.label_prefix must be up to 32 letters, digits, '_', '-', '.' or ':'."
        )
    types_raw = raw.get("label_types") or []
    if not isinstance(types_raw, list) or len(types_raw) > MAX_LABEL_TYPES:
        raise DecisionConfigError(
            f"decision.label_types must be a list of at most {MAX_LABEL_TYPES} STIX object types."
        )
    for stix_type in types_raw:
        if not isinstance(stix_type, str) or not _STIX_TYPE_RE.match(stix_type):
            raise DecisionConfigError(
                f"decision.label_types: {stix_type!r} is not a STIX object type such as 'indicator'."
            )
    return DecisionConfig(
        choices=choices,
        confidence_floor=_floor(raw.get("confidence_floor")),
        model=model.strip() if isinstance(model, str) else None,
        provider_id=provider_id,
        output=output,
        label_prefix=prefix,
        label_types=tuple(dict.fromkeys(types_raw)),
    )


def is_decision_agent(agent: Any) -> bool:
    from app.llm.agent_model import LLM_MODEL_SOURCE_DECISION

    return getattr(agent, "llm_model_source", None) == LLM_MODEL_SOURCE_DECISION


async def turns_skip_chat_model(db: AsyncSession, agent_id: Any) -> bool:
    """Whether *agent_id*'s turns never reach a chat model: a ``skip_llm``
    pipeline, a decision agent or a flow agent. Their conversations need no
    compaction and no memory management, which would each resolve a chat
    model for nothing."""
    from sqlalchemy import or_, select

    from app.llm.agent_model import LLM_MODEL_SOURCES_WITHOUT_CHAT_MODEL
    from app.models.agent import Agent

    # One boolean, read like the single ``skip_llm`` column it replaces.
    skips = (
        await db.execute(
            select(
                or_(
                    Agent.skip_llm.is_(True),
                    Agent.llm_model_source.in_(LLM_MODEL_SOURCES_WITHOUT_CHAT_MODEL),
                ).label("skip_llm")
            ).where(Agent.id == agent_id)
        )
    ).scalar_one_or_none()
    return bool(skips)


def decision_output_schema(choices: dict[str, str] | list[str]) -> dict[str, Any]:
    """The JSON Schema of a decision agent's answer, for callers that read it."""
    labels = list(choices)
    return {
        "type": "object",
        "properties": {
            "decision": {"type": "string", "enum": [*labels, UNCERTAIN]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "probabilities": {"type": "object", "additionalProperties": {"type": "number"}},
            "model_choice": {"type": "string", "enum": labels},
            "input_truncated": {"type": "boolean"},
        },
        "required": ["decision", "confidence"],
        "additionalProperties": False,
    }


def _error(message: str, *, model_called: bool) -> DecisionTurn:
    return DecisionTurn(json.dumps({"error": message}), error=True, model_called=model_called)


async def run_decision_turn(
    db: AsyncSession,
    agent: Any,
    *,
    state: str,
    user_id: str | None,
) -> DecisionTurn:
    """Ask the decision model which of the agent's labels *state* belongs to."""
    from app.services.flow_classifier import (
        MAX_INSTRUCTIONS_CHARS,
        MAX_STATE_CHARS,
        ClassifierError,
        classify,
    )
    from app.services.flow_llm import decision_model

    try:
        cfg = parse_decision_config(getattr(agent, "config", None))
    except DecisionConfigError as exc:
        return _error(str(exc), model_called=False)

    model, provider_id = cfg.model, cfg.provider_id
    if model is None:
        model, provider_id = await decision_model(db)
    if not model:
        return _error(
            "No decision model is set: an administrator sets the Decision Model in "
            "Settings > AI and models > Models, or the agent names one in config.decision.model.",
            model_called=False,
        )

    text = (state or "").strip()
    if not text:
        return _error("There is nothing to decide on: the input is empty.", model_called=False)
    bundle: dict[str, Any] | None = None
    if cfg.output == OUTPUT_BUNDLE_LABEL:
        located = _input_bundle(text)
        if located is None:
            return _error(
                "This decision agent labels a STIX bundle, and the input carries none.",
                model_called=False,
            )
        bundle, text = located
        if not _label_targets(bundle, cfg.label_types):
            return _error(
                "The STIX bundle holds no object to label: "
                + (
                    f"none of type {', '.join(cfg.label_types)}."
                    if cfg.label_types
                    else "it is empty."
                ),
                model_called=False,
            )
    truncated = len(text) > MAX_STATE_CHARS
    if truncated:
        text = text[:MAX_STATE_CHARS]

    question = (getattr(agent, "persona", None) or "").strip() or _DEFAULT_QUESTION
    try:
        decision = await classify(
            db,
            provider_id=provider_id,
            model=model,
            state=text,
            instructions=question[:MAX_INSTRUCTIONS_CHARS],
            choices=cfg.choices,
            user_id=user_id,
            trace_name="decision_agent",
        )
    except ClassifierError as exc:
        return _error(str(exc), model_called=True)

    answer: dict[str, Any] = {
        "decision": decision.choice,
        "confidence": round(decision.confidence, 4),
        "probabilities": {k: round(v, 4) for k, v in decision.probabilities.items()},
    }
    if decision.confidence < cfg.confidence_floor:
        answer["decision"] = UNCERTAIN
        answer["model_choice"] = decision.choice
    if truncated:
        answer["input_truncated"] = True
    if bundle is not None:
        label = f"{cfg.label_prefix}{answer['decision']}"
        for obj in _label_targets(bundle, cfg.label_types):
            labels = obj.get("labels")
            labels = list(labels) if isinstance(labels, list) else []
            if label not in labels:
                labels.append(label)
            obj["labels"] = labels
        return DecisionTurn(json.dumps(bundle), error=False, model_called=True)
    return DecisionTurn(json.dumps(answer), error=False, model_called=True)


def _input_bundle(text: str) -> tuple[dict[str, Any], str] | None:
    """The STIX bundle *text* carries, and the state the model reads.

    The state is the instructions sent ahead of the bundle and the bundle in
    compact JSON: a playbook sends it indented, which would spend the model's
    context on whitespace.
    """
    from app.tools.session_input import locate_input_document

    found = locate_input_document(text)
    if found is None:
        return None
    document, start, _end = found
    if not (
        isinstance(document, dict)
        and document.get("type") == "bundle"
        and isinstance(document.get("objects"), list)
    ):
        return None
    head = text[:start].strip()
    compact = json.dumps(document, separators=(",", ":"), ensure_ascii=False)
    return document, f"{head}\n\n{compact}" if head else compact


def _label_targets(bundle: dict[str, Any], types: tuple[str, ...]) -> list[dict[str, Any]]:
    """The objects of *bundle* the decision label goes on."""
    objects = [o for o in bundle.get("objects", []) if isinstance(o, dict)]
    if types:
        return [o for o in objects if o.get("type") in types]
    return objects[:1]
