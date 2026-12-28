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

"""Built-in tools of the Training planning board, for an agent that delivers it.

Contract: ``dev-docs/training.md`` > Planning board. An agent subscribed to
the ``training_job.*`` platform events wakes on the board and works it with
these: read the plan and one job (a self-contained item with its next action),
plan a job, change its plan, start, cancel, run again, deliver. Each rides
``services/evaluation/training/actions.py`` (administrators only, the agentic
licence to create or start, audit, events), as the flow nodes do.

They are evaluation tools (``EVALUATION_TOOL_NAMES``): registered with them by
``build_evaluation_tools``, withheld while evaluation is off.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.utils import format_exception_message
from app.services.evaluation.training import actions
from app.services.evaluation.training.plan import STAGES
from app.tools.base import ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

TRAINING_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "list_training_plan",
        "get_training_job",
        "next_training_job",
        "plan_training_job",
        "update_training_plan",
        "start_training_job",
        "cancel_training_job",
        "rerun_training_job",
        "deliver_training_job",
    }
)

_PLAN_PROPERTIES: dict[str, Any] = {
    "objective": {"type": "string", "description": "The brief."},
    "priority": {"type": "string", "enum": ["low", "normal", "high", "urgent"]},
    "planned_start_at": {"type": "string", "description": "ISO 8601 with offset; empty: when its runner is free."},
    "acceptance_verdict": {
        "type": "string",
        "enum": ["much_better", "better", "similar", ""],
        "description": "Lowest held-out verdict that delivers it.",
    },
}


def _definitions() -> list[ToolDefinition]:
    job_id = {"type": "string"}
    only_job = {"type": "object", "properties": {"job_id": job_id}, "required": ["job_id"]}
    return [
        ToolDefinition(
            name="list_training_plan",
            effects=Effects.READ,
            answers_data=True,
            source="builtin:platform",
            description="The Training planning board: every job as a plan item, most urgent first.",
            input_schema={
                "type": "object",
                "properties": {
                    "stages": {"type": "array", "items": {"type": "string", "enum": list(STAGES)}},
                    "runner_id": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
        ),
        ToolDefinition(
            name="get_training_job",
            effects=Effects.READ,
            answers_data=True,
            source="builtin:platform",
            description=(
                "One training job as a self-contained plan item: plan, settings, data, runner and GPUs, progress, "
                "verdict, error, log tail and next_action {kind, reason, tool}."
            ),
            input_schema=only_job,
        ),
        ToolDefinition(
            name="next_training_job",
            effects=Effects.ASKS,
            source="builtin:platform",
            description="The planned job to start next (due, its runner online and free), or null.",
            input_schema={"type": "object", "properties": {"runner_id": {"type": "string"}}},
        ),
        ToolDefinition(
            name="plan_training_job",
            effects=Effects.ASKS,
            source="builtin:platform",
            description=(
                "Plan a training job as a draft. SFT trains on a dataset; DPO on a run's weak answers "
                "(source_run_id). evaluation_id scores its held-out entries."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "base_model": {"type": "string", "description": "Hugging Face id."},
                    "method": {"type": "string", "enum": ["sft", "dpo"]},
                    "adapter": {"type": "string", "enum": ["lora", "qlora"]},
                    "dataset_id": {"type": "string"},
                    "runner_id": {"type": "string"},
                    "evaluation_id": {"type": "string"},
                    "source_run_id": {"type": "string"},
                    "eval_ratio": {"type": "number", "description": "Held-out share, 0 to 0.5."},
                    "hyperparameters": {"type": "object"},
                    "system_prompt": {"type": "string"},
                    **_PLAN_PROPERTIES,
                },
                "required": ["name", "base_model", "dataset_id"],
            },
        ),
        ToolDefinition(
            name="update_training_plan",
            effects=Effects.CHANGES,
            source="builtin:platform",
            description="Change a job's plan, and a draft's runner; only the fields given.",
            input_schema={
                "type": "object",
                "properties": {"job_id": job_id, "runner_id": {"type": "string"}, **_PLAN_PROPERTIES},
                "required": ["job_id"],
            },
        ),
        ToolDefinition(
            name="start_training_job",
            effects=Effects.ADDS,
            source="builtin:platform",
            description="Start a planned job on its runner; refused with the reason.",
            input_schema=only_job,
        ),
        ToolDefinition(
            name="cancel_training_job",
            effects=Effects.CHANGES,
            source="builtin:platform",
            description="Stop a queued or running training job.",
            input_schema=only_job,
        ),
        ToolDefinition(
            name="rerun_training_job",
            effects=Effects.PRODUCES,
            source="builtin:platform",
            description="Run a job again as a new draft (plan fields change the copy), started unless start is false.",
            input_schema={
                "type": "object",
                "properties": {"job_id": job_id, "start": {"type": "boolean"}, **_PLAN_PROPERTIES},
                "required": ["job_id"],
            },
        ),
        ToolDefinition(
            name="deliver_training_job",
            effects=Effects.ASKS,
            source="builtin:platform",
            description="Deliver a completed job; the note says where its adapter is served.",
            input_schema={
                "type": "object",
                "properties": {"job_id": job_id, "note": {"type": "string"}},
                "required": ["job_id"],
            },
        ),
    ]


def _plan_fields(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {k: kwargs[k] for k in _PLAN_PROPERTIES if k in kwargs}


def build_training_tools(user_id: str) -> tuple[list[ToolDefinition], dict[str, Callable[..., Awaitable[str]]]]:
    """The training tools' definitions and handlers, acting as *user_id*."""

    async def _answer(name: str, call: Awaitable[Any]) -> str:
        try:
            return json.dumps(await call, ensure_ascii=False, default=str)
        except actions.TrainingActionError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            logger.error("%s tool failed: %s", name, format_exception_message(exc), exc_info=True)
            return f"Error: {name} failed."

    async def _list(stages: list[str] | None = None, runner_id: str = "", limit: int = 50) -> str:
        return await _answer(
            "list_training_plan", actions.list_plan(user_id, stages=stages, runner_id=runner_id, limit=limit)
        )

    async def _get(job_id: str) -> str:
        return await _answer("get_training_job", actions.get(user_id, job_id))

    async def _next(runner_id: str = "") -> str:
        async def _call() -> dict[str, Any]:
            return {"job": await actions.next_job(user_id, runner_id=runner_id)}

        return await _answer("next_training_job", _call())

    async def _plan(**kwargs: Any) -> str:
        return await _answer("plan_training_job", actions.plan_job(user_id, kwargs))

    async def _update(job_id: str, **kwargs: Any) -> str:
        fields = _plan_fields(kwargs)
        if "runner_id" in kwargs:
            fields["runner_id"] = kwargs["runner_id"]
        return await _answer("update_training_plan", actions.update_plan(user_id, job_id, fields))

    async def _start(job_id: str) -> str:
        return await _answer("start_training_job", actions.start(user_id, job_id))

    async def _cancel(job_id: str) -> str:
        return await _answer("cancel_training_job", actions.cancel(user_id, job_id))

    async def _rerun(job_id: str, start: bool = True, **kwargs: Any) -> str:
        return await _answer(
            "rerun_training_job", actions.rerun(user_id, job_id, start_now=bool(start), changes=_plan_fields(kwargs))
        )

    async def _deliver(job_id: str, note: str = "") -> str:
        return await _answer("deliver_training_job", actions.deliver(user_id, job_id, note))

    handlers: dict[str, Callable[..., Awaitable[str]]] = {
        "list_training_plan": _list,
        "get_training_job": _get,
        "next_training_job": _next,
        "plan_training_job": _plan,
        "update_training_plan": _update,
        "start_training_job": _start,
        "cancel_training_job": _cancel,
        "rerun_training_job": _rerun,
        "deliver_training_job": _deliver,
    }
    return _definitions(), handlers
