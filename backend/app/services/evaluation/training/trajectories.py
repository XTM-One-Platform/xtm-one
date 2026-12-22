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

"""Training trajectories: whole agent runs, rebuilt from the traces of evaluation runs.

An evaluation run leaves one LLM trace per entry. A **trajectory** is that
trace read back as the conversation the model had (``dev-docs/training.md`` >
Trajectories): the system prompt, the tools it was offered, every assistant
turn with its tool calls, every tool result, the answer. A dataset entry that
holds one (``dataset_trajectories``) trains a model to redo the run inside the
agent loop, where a single-turn row only teaches the answer.

Where each part comes from:

* the conversation is the input of the run's **last model call** (the agent
  loop sends the whole transcript every time) followed by what that call
  returned: the answer, or, when a tool's result ended the run as its answer
  (the loop's ``finalize_on_tool``), the call of that tool. It is written in
  the OpenAI chat shape by the builder every OpenAI-compatible provider uses
  (``build_openai_messages``): what a served open-weight model receives from
  the loop. The transcript is the one that call was sent: an earlier tool
  result the loop had shortened by then is the shortened one;
* the tools are the ones the trace recorded with their JSON schema
  (``langfuse_tracing.keep_tool_schemas``, asked by the turn an evaluation
  scores), every tool the run was offered at some call. A trace written
  before schemas were kept has names and descriptions only, and gives no
  trajectory, whether or not the run called one of them: a tool rendered
  without its parameters, or left out, is not what the model is served.

Selection (:func:`collect`): the results of the chosen runs, scored at or
above a minimum on the judge's score or on one quality metric, **never an
entry one of the excluded evaluations scores on** (matched by entry and by
prompt text, so a copy of a test entry in another dataset is left out too),
and one trajectory per prompt, the best scored. :func:`preview` shows what a
build would keep and why the rest is left out; :func:`build_dataset` writes
the dataset.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.llm.base import ChatMessage, build_openai_messages
from app.llm.openai_compat import openai_function_tools
from app.models.agent import Agent
from app.models.dataset import Dataset, DatasetEntry, EvaluationDataset
from app.models.dataset_trajectory import DatasetTrajectory
from app.models.dataset_version import DatasetVersion, DatasetVersionEntry
from app.models.evaluation import Evaluation, EvaluationResult, EvaluationResultTrace, EvaluationRun
from app.models.evaluation_metric import EvaluationMetric
from app.models.llm_trace import LLMSpan, LLMTrace
from app.services.evaluation.dataset_versioning import bump_version
from app.services.evaluation.metric_package.directions import HIGHER_IS_BETTER, is_quality_key, metric_direction
from app.services.evaluation.metric_package.families import CLASSIFICATION
from app.services.langfuse_tracing import (
    CONTINUATION_OBSERVATION_KIND,
    EMPTY_RESPONSE_RETRY_OBSERVATION_KIND,
    FINAL_LLM_CALL_SKIPPED_KEY,
    LLM_GENERATION_OBSERVATION_KIND,
    TOOL_SCHEMAS_KEY,
)
from app.services.tracing.payload_offload import resolve_payload
from app.services.tracing.prompt_chain import is_format2, rebuild_input
from app.tools.base import ToolCall, ToolDefinition

#: Most runs one build reads, and most results across them.
MAX_SOURCE_RUNS = 50
MAX_RESULTS = 5000
#: Most entries one build writes.
MAX_ENTRIES = 2000
#: Most characters a trajectory holds (messages and tools, as JSON).
MAX_TRAJECTORY_CHARS = 2_000_000
#: Most trajectories a preview describes.
MAX_PREVIEW = 500
_PROMPT_EXCERPT = 240

#: The calls that complete an answer the loop's own call left cut or empty:
#: after one, no single call wrote the answer.
_ANSWER_COMPLETIONS = frozenset({CONTINUATION_OBSERVATION_KIND, EMPTY_RESPONSE_RETRY_OBSERVATION_KIND})

# Why a result gives no trajectory. Kept as plain keys: the page names them.
BELOW_MIN_SCORE = "below_min_score"
NOT_SCORED = "not_scored"
EVALUATION_ENTRY = "evaluation_entry"
EXECUTION_ANOMALY = "execution_anomaly"
NO_PROMPT = "no_prompt"
HAS_FILES = "has_files"
NO_TRACE = "no_trace"
NO_MODEL_CALL = "no_model_call"
NO_TOOL_SCHEMAS = "no_tool_schemas"
NO_FINAL_ANSWER = "no_final_answer"
ANSWER_IN_SEVERAL_CALLS = "answer_in_several_calls"
ANSWER_NOT_SCORED = "answer_not_scored"
UNPAIRED_TOOL_CALLS = "unpaired_tool_calls"
UNSUPPORTED_CONTENT = "unsupported_content"
TOO_LARGE = "too_large"
BETTER_FOR_SAME_PROMPT = "better_for_same_prompt"
OVER_LIMIT = "over_limit"


class TrajectoryBuildError(ValueError):
    """A build the request cannot make; the message says why."""


class NoTrajectoryError(Exception):
    """A trace that gives no trajectory; ``reason`` is one of the keys above."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ── A trace as a conversation ───────────────────────────────────────────────


@dataclass(frozen=True)
class Trajectory:
    """One agent run in the OpenAI chat shape, and what the lists show of it."""

    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]

    @property
    def assistant_turns(self) -> int:
        return sum(1 for m in self.messages if m["role"] == "assistant")

    @property
    def called(self) -> list[str]:
        """The name of every tool call, in order."""
        return [c["function"]["name"] for m in self.messages for c in m.get("tool_calls") or []]

    @property
    def tool_names(self) -> list[str]:
        """The tools called, most called first."""
        counts: dict[str, int] = {}
        for name in self.called:
            counts[name] = counts.get(name, 0) + 1
        return sorted(counts, key=lambda n: (-counts[n], n))

    @property
    def characters(self) -> int:
        return len(json.dumps(self.messages, ensure_ascii=False)) + len(json.dumps(self.tools, ensure_ascii=False))

    def row(self) -> dict[str, Any]:
        """The trainer's trajectory row (``apps/trainer/src/xtm_one_trainer/data.py``)."""
        return {"messages": self.messages, "tools": self.tools}


def _chat_messages(recorded: Any) -> list[ChatMessage]:
    """The transcript a trace recorded (``serialize_messages``), as the loop's own messages."""
    if not isinstance(recorded, list) or not recorded:
        raise NoTrajectoryError(NO_MODEL_CALL)
    messages: list[ChatMessage] = []
    for item in recorded:
        if not isinstance(item, dict) or item.get("role") not in ("system", "user", "assistant", "tool"):
            raise NoTrajectoryError(UNSUPPORTED_CONTENT)
        content = item.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise NoTrajectoryError(UNSUPPORTED_CONTENT)
        calls: list[ToolCall] = []
        for call in item.get("tool_calls") or []:
            if not isinstance(call, dict) or not call.get("id") or not call.get("name"):
                raise NoTrajectoryError(UNSUPPORTED_CONTENT)
            arguments = call.get("arguments")
            calls.append(
                ToolCall(
                    id=str(call["id"]),
                    name=str(call["name"]),
                    arguments=arguments if isinstance(arguments, dict) else {},
                )
            )
        tool_call_id = item.get("tool_call_id")
        messages.append(
            ChatMessage(
                role=item["role"],
                content=content,
                tool_calls=calls or None,
                tool_call_id=str(tool_call_id) if tool_call_id else None,
            )
        )
    return messages


def _last_turn(output: Any, ended_on_tool: bool) -> ChatMessage:
    """What the run's last model call returned, as the conversation's last turn.

    Its answer; or, for a run a tool's result ended, the call of that tool
    (the loop returned the tool's output and never asked the model again). A
    call that asks for a tool on any other run stopped unanswered (a budget, a
    cancel): no ending to learn.
    """
    recorded = output.get("tool_calls") if isinstance(output, dict) else None
    text = output.get("content") if isinstance(output, dict) else output
    if recorded:
        if not ended_on_tool:
            raise NoTrajectoryError(NO_FINAL_ANSWER)
        calls: list[ToolCall] = []
        for call in recorded if isinstance(recorded, list) else [None]:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict) or not call.get("id") or not function.get("name"):
                raise NoTrajectoryError(UNSUPPORTED_CONTENT)
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError as exc:
                    raise NoTrajectoryError(UNSUPPORTED_CONTENT) from exc
            if not isinstance(arguments, dict):
                raise NoTrajectoryError(UNSUPPORTED_CONTENT)
            calls.append(ToolCall(id=str(call["id"]), name=str(function["name"]), arguments=arguments))
        return ChatMessage(role="assistant", content=text if isinstance(text, str) else "", tool_calls=calls)
    if not isinstance(text, str) or not text.strip():
        raise NoTrajectoryError(NO_FINAL_ANSWER)
    return ChatMessage(role="assistant", content=text)


def _function_tools(schemas: Any) -> list[dict[str, Any]]:
    """The recorded tools as OpenAI function tools, each with its parameters."""
    if not isinstance(schemas, list):
        return []
    definitions: list[ToolDefinition] = []
    for item in schemas:
        if not isinstance(item, dict) or not item.get("name") or not isinstance(item.get("parameters"), dict):
            raise NoTrajectoryError(NO_TOOL_SCHEMAS)
        definitions.append(
            ToolDefinition(
                name=str(item["name"]), description=str(item.get("description") or ""), input_schema=item["parameters"]
            )
        )
    return openai_function_tools(definitions, None) or []


def _offered_names(recorded: Any) -> set[str]:
    """The names of the tools a model call's trace says it was offered."""
    if not isinstance(recorded, list):
        return set()
    return {str(item["name"]) for item in recorded if isinstance(item, dict) and item.get("name")}


def pairing_problem(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> bool:
    """Whether the conversation breaks what the trainer requires of a trajectory row.

    The same rules as ``xtm_one_trainer.data.check_trajectory`` (pinned by
    ``tests/test_training_trajectories.py``): every call names an offered tool
    and is answered once, before the next turn, and the assistant's turn comes
    last (its answer, or the calls a run ends on).
    """
    offered = {tool["function"]["name"] for tool in tools}
    pending: list[str] = []
    for message in messages:
        if message["role"] == "tool":
            if message.get("tool_call_id") not in pending:
                return True
            pending.remove(message["tool_call_id"])
            continue
        if pending:
            return True
        calls = message.get("tool_calls") or []
        ids = [call["id"] for call in calls]
        if len(set(ids)) != len(ids) or any(call["function"]["name"] not in offered for call in calls):
            return True
        pending = ids
    return messages[-1]["role"] != "assistant"


def trajectory_from_trace(
    transcript: Any, output: Any, tool_schemas: Any, *, offered: Any = None, ended_on_tool: bool = False
) -> Trajectory:
    """The conversation of one run: its last model call's input, then what the call returned.

    *transcript* is that call's recorded messages, *output* what it returned,
    *tool_schemas* the tools the trace recorded with their schema and *offered*
    the tools it says that call was given (name and description, as every
    trace records them); *ended_on_tool* says a tool's result ended the run as
    its answer. Raises :class:`NoTrajectoryError` with the reason when the
    trace gives no trajectory.
    """
    messages = build_openai_messages([*_chat_messages(transcript), _last_turn(output, ended_on_tool)])
    for message in messages:
        if message["role"] == "assistant":
            # No text beside the calls is an empty text, as the trainer renders it.
            message["content"] = message["content"] or ""
    tools = _function_tools(tool_schemas)
    used = any(m.get("tool_calls") or m["role"] == "tool" for m in messages)
    # A tool the model read without calling it is part of what it was served too.
    if (used and not tools) or _offered_names(offered) - {tool["function"]["name"] for tool in tools}:
        raise NoTrajectoryError(NO_TOOL_SCHEMAS)
    if pairing_problem(messages, tools):
        raise NoTrajectoryError(UNPAIRED_TOOL_CALLS)
    trajectory = Trajectory(messages=messages, tools=tools)
    if trajectory.characters > MAX_TRAJECTORY_CHARS:
        raise NoTrajectoryError(TOO_LARGE)
    return trajectory


def ends_on_scored_answer(trajectory: Trajectory, scored: str | None) -> bool:
    """Whether the run's last turn is what the evaluation scored.

    A turn that calls the tool whose result ended the run is: the loop
    returned that result. An answer is when the scored text holds it or is
    held by it, spacing aside: the turn may have delivered more than its last
    call wrote (an earlier part of the reply), or less. Any other answer was
    written elsewhere (a callback that resumed the entry, an agent the run was
    handed to): the score says nothing of this run's ending.
    """
    last = trajectory.messages[-1]
    if last.get("tool_calls"):
        return True
    answer, scored_text = " ".join(last["content"].split()), " ".join((scored or "").split())
    return bool(scored_text) and (answer in scored_text or scored_text in answer)


def _metadata(span: Any) -> dict[str, Any]:
    return span.metadata_json if isinstance(span.metadata_json, dict) else {}


async def full_call_input(
    call_input: Any, trace_input: Any, span_id: str, span_inputs: Callable[[], Awaitable[dict[str, Any]]]
) -> Any:
    """The prompt the call received: a format-2 input stores only what changed since the previous call.

    Raises :class:`NoTrajectoryError` when the earlier calls cannot be read: a
    partial transcript would train on a conversation that never happened.
    """
    if not is_format2(call_input):
        return call_input
    try:
        rebuilt = await rebuild_input(trace_input, await span_inputs(), span_id, resolve=resolve_payload)
    except Exception as exc:
        raise NoTrajectoryError(NO_TRACE) from exc
    if rebuilt is None or rebuilt["earlier_context_unavailable"]:
        raise NoTrajectoryError(NO_TRACE)
    return rebuilt


async def load_trajectory(db: AsyncSession, trace_id: uuid.UUID) -> Trajectory:
    """The trajectory of one agent trace; :class:`NoTrajectoryError` says why there is none."""
    spans = (
        await db.execute(
            select(LLMSpan.id, LLMSpan.metadata_json, LLMSpan.level)
            .where(LLMSpan.trace_id == trace_id)
            .order_by(LLMSpan.position, LLMSpan.started_at)
        )
    ).all()
    kinds = [_metadata(span).get("observation_kind") for span in spans]
    last = max((i for i, kind in enumerate(kinds) if kind == LLM_GENERATION_OBSERVATION_KIND), default=None)
    if last is None or spans[last].level == "ERROR":
        raise NoTrajectoryError(NO_MODEL_CALL)
    after = range(last + 1, len(spans))
    if any(kinds[i] in _ANSWER_COMPLETIONS for i in after):
        # The answer was put together from several calls: none of them wrote it whole.
        raise NoTrajectoryError(ANSWER_IN_SEVERAL_CALLS)
    call_input, call_output = (
        await db.execute(select(LLMSpan.input, LLMSpan.output).where(LLMSpan.id == spans[last].id))
    ).one()
    trace_input = await db.scalar(select(LLMTrace.input).where(LLMTrace.id == trace_id))
    try:
        call_input = await resolve_payload(call_input)
        call_output = await resolve_payload(call_output)
        trace_input = await resolve_payload(trace_input)
    except Exception as exc:
        raise NoTrajectoryError(NO_TRACE) from exc

    async def _span_inputs() -> dict[str, Any]:
        rows = await db.execute(select(LLMSpan.id, LLMSpan.input).where(LLMSpan.trace_id == trace_id))
        return {str(span_id): stored for span_id, stored in rows.all()}

    call_input = await full_call_input(call_input, trace_input, str(spans[last].id), _span_inputs)
    return trajectory_from_trace(
        call_input.get("messages") if isinstance(call_input, dict) else None,
        call_output,
        trace_input.get(TOOL_SCHEMAS_KEY) if isinstance(trace_input, dict) else None,
        offered=call_input.get("tools") if isinstance(call_input, dict) else None,
        ended_on_tool=any(_metadata(spans[i]).get(FINAL_LLM_CALL_SKIPPED_KEY) is True for i in after),
    )


# ── Selection ───────────────────────────────────────────────────────────────


def prompt_key(prompt: str | None) -> str:
    """What makes two entries the same question: the prompt, spacing aside."""
    return hashlib.sha256(" ".join((prompt or "").split()).encode("utf-8")).hexdigest()


@dataclass
class Candidate:
    """One evaluation result, and the trajectory it gives or why it gives none."""

    result_id: uuid.UUID
    run_id: uuid.UUID
    evaluation_id: uuid.UUID
    agent_id: uuid.UUID | None
    agent_name: str | None
    model: str | None
    entry: DatasetVersionEntry | DatasetEntry
    live_entry_id: uuid.UUID | None
    score: float | None
    trace_id: uuid.UUID | None = None
    trajectory: Trajectory | None = None
    skipped: str | None = None

    def summary(self) -> dict[str, Any]:
        prompt = " ".join((self.entry.input_prompt or "").split())
        out: dict[str, Any] = {
            "result_id": str(self.result_id),
            "run_id": str(self.run_id),
            "evaluation_id": str(self.evaluation_id),
            "agent_name": self.agent_name,
            "model": self.model,
            "entry_description": self.entry.description,
            "prompt_excerpt": prompt[:_PROMPT_EXCERPT],
            "score": self.score,
            "skipped": self.skipped,
        }
        if self.trajectory is not None:
            out.update(
                assistant_turns=self.trajectory.assistant_turns,
                tool_calls=len(self.trajectory.called),
                tool_names=self.trajectory.tool_names,
                characters=self.trajectory.characters,
            )
        return out


@dataclass
class Selection:
    """What the chosen runs give: the candidates, and what the page needs beside them."""

    candidates: list[Candidate] = field(default_factory=list)
    family: str | None = None
    #: The quality metrics the runs logged, a minimum may be set on.
    metric_keys: list[str] = field(default_factory=list)
    judge_scored: bool = False

    @property
    def kept(self) -> list[Candidate]:
        return [c for c in self.candidates if c.trajectory is not None and c.skipped is None]

    @property
    def skipped(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for candidate in self.candidates:
            if candidate.skipped:
                counts[candidate.skipped] = counts.get(candidate.skipped, 0) + 1
        return dict(sorted(counts.items()))


def check_metric(metric_key: str | None) -> str | None:
    """The metric a minimum is set on (``None``: the judge's score); refused unless higher is better."""
    if metric_key is None or not metric_key.strip():
        return None
    key = metric_key.strip()
    if not is_quality_key(key) or metric_direction(key) != HIGHER_IS_BETTER:
        raise TrajectoryBuildError(f"metric_key: '{key}' is not a quality metric where higher is better.")
    return key


async def _runs(db: AsyncSession, run_ids: list[uuid.UUID]) -> list[EvaluationRun]:
    ids = list(dict.fromkeys(run_ids))
    if not ids:
        raise TrajectoryBuildError("Choose at least one evaluation run.")
    if len(ids) > MAX_SOURCE_RUNS:
        raise TrajectoryBuildError(f"At most {MAX_SOURCE_RUNS} runs can be read at once.")
    runs = list((await db.execute(select(EvaluationRun).where(EvaluationRun.id.in_(ids)))).scalars().all())
    if len(runs) != len(ids):
        raise TrajectoryBuildError("An evaluation run was not found.")
    for run in runs:
        # A placebo arm or a variant ran another configuration than the agent's:
        # its answers would train the agent on what it does not do.
        if run.agent_id is None or run.arm != "real" or run.variant_id is not None:
            raise TrajectoryBuildError(
                "Only the runs of an agent as configured hold trajectories: a flow, a bare model, "
                "imported answers, placebo arms and variants do not."
            )
    return runs


async def excluded_entries(db: AsyncSession, evaluation_ids: list[uuid.UUID]) -> tuple[set[uuid.UUID], set[str]]:
    """The entries the evaluations score on: their live ids, and the prompts of every version."""
    if not evaluation_ids:
        return set(), set()
    datasets = select(EvaluationDataset.dataset_id).where(EvaluationDataset.evaluation_id.in_(evaluation_ids))
    ids: set[uuid.UUID] = set()
    prompts: set[str] = set()
    for entry_id, prompt in (
        await db.execute(
            select(DatasetEntry.id, DatasetEntry.input_prompt).where(DatasetEntry.dataset_id.in_(datasets))
        )
    ).all():
        ids.add(entry_id)
        prompts.add(prompt_key(prompt))
    # A run pinned on an older version scored entries edited or deleted since.
    frozen = await db.execute(
        select(DatasetVersionEntry.entry_id, DatasetVersionEntry.input_prompt)
        .join(DatasetVersion, DatasetVersion.id == DatasetVersionEntry.version_id)
        .where(DatasetVersion.dataset_id.in_(datasets))
    )
    for entry_id, prompt in frozen.all():
        if entry_id is not None:
            ids.add(entry_id)
        prompts.add(prompt_key(prompt))
    return ids, prompts


def _judge_ran(run: EvaluationRun) -> bool:
    """Whether the run's results carry a judge score (``scorer_selection``: ``[]`` is off)."""
    return run.scorer_selection is None or "judge" in run.scorer_selection


async def _metric_keys(db: AsyncSession, run_ids: list[uuid.UUID]) -> list[str]:
    keys = (
        await db.execute(select(EvaluationMetric.key).where(EvaluationMetric.run_id.in_(run_ids)).distinct())
    ).scalars()
    return sorted(k for k in keys if is_quality_key(k) and metric_direction(k) == HIGHER_IS_BETTER)


async def collect(
    db: AsyncSession,
    *,
    run_ids: list[uuid.UUID],
    min_score: float,
    metric_key: str | None = None,
    excluded_evaluation_ids: list[uuid.UUID] | None = None,
    max_entries: int = MAX_ENTRIES,
) -> Selection:
    """The trajectories the runs give, and every result left out with its reason.

    Traces are read only for the results the cheap rules keep, the best scored
    of each prompt first: a result whose trace gives no trajectory hands its
    prompt to the next best.
    """
    metric = check_metric(metric_key)
    runs = {run.id: run for run in await _runs(db, run_ids)}
    evaluations = {
        e.id: e
        for e in (
            await db.execute(select(Evaluation).where(Evaluation.id.in_({r.evaluation_id for r in runs.values()})))
        ).scalars()
    }
    families = {e.family for e in evaluations.values()}
    if len(families) > 1:
        raise TrajectoryBuildError(
            "The runs come from evaluations of different families: build one dataset per family."
        )
    agents = {
        agent_id: name
        for agent_id, name in (
            await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_({r.agent_id for r in runs.values()})))
        ).all()
    }
    selection = Selection(
        family=next(iter(families), None),
        metric_keys=await _metric_keys(db, list(runs)),
        judge_scored=any(_judge_ran(run) for run in runs.values()),
    )
    excluded_ids, excluded_prompts = await excluded_entries(db, list(excluded_evaluation_ids or []))

    rows = (
        await db.execute(
            select(
                EvaluationResult.id,
                EvaluationResult.run_id,
                EvaluationResult.entry_id,
                EvaluationResult.version_entry_id,
                EvaluationResult.score,
                EvaluationResult.is_reused,
                EvaluationResult.is_judge_failure,
                EvaluationResult.execution_anomaly_kind,
            )
            .where(EvaluationResult.run_id.in_(list(runs)))
            .order_by(EvaluationResult.created_at, EvaluationResult.id)
            .limit(MAX_RESULTS + 1)
        )
    ).all()
    if len(rows) > MAX_RESULTS:
        raise TrajectoryBuildError(f"The runs hold more than {MAX_RESULTS} results: choose fewer runs.")
    frozen = {
        e.id: e
        for e in (
            await db.execute(
                select(DatasetVersionEntry).where(
                    DatasetVersionEntry.id.in_({r.version_entry_id for r in rows if r.version_entry_id})
                )
            )
        ).scalars()
    }
    # A run older than dataset versions scored the live entry.
    live = {
        e.id: e
        for e in (
            await db.execute(
                select(DatasetEntry).where(
                    DatasetEntry.id.in_({r.entry_id for r in rows if r.entry_id and not r.version_entry_id})
                )
            )
        ).scalars()
    }
    metric_values: dict[uuid.UUID, float] = {}
    if metric is not None:
        metric_values = {
            result_id: value
            for result_id, value in (
                await db.execute(
                    select(EvaluationMetric.result_id, EvaluationMetric.value).where(
                        EvaluationMetric.run_id.in_(list(runs)), EvaluationMetric.key == metric
                    )
                )
            ).all()
            if value is not None
        }
    traces: dict[uuid.UUID, uuid.UUID] = {}
    for result_id, trace_id in (
        await db.execute(
            select(EvaluationResultTrace.result_id, EvaluationResultTrace.trace_id)
            .where(
                EvaluationResultTrace.result_id.in_([r.id for r in rows]),
                EvaluationResultTrace.trace_role == "agent",
            )
            .order_by(EvaluationResultTrace.trace_order.desc())
        )
    ).all():
        traces[result_id] = trace_id  # the first in order wins: the agent's own trace

    by_prompt: dict[str, list[Candidate]] = {}
    for row in rows:
        entry = frozen.get(row.version_entry_id) or live.get(row.entry_id)
        if entry is None:
            continue
        run = runs[row.run_id]
        if metric is not None:
            score = metric_values.get(row.id)
        else:
            score = row.score if _judge_ran(run) and not row.is_judge_failure else None
        live_entry_id = entry.entry_id if isinstance(entry, DatasetVersionEntry) else entry.id
        candidate = Candidate(
            result_id=row.id,
            run_id=run.id,
            evaluation_id=run.evaluation_id,
            agent_id=run.agent_id,
            agent_name=agents.get(run.agent_id),
            model=run.model_id,
            entry=entry,
            live_entry_id=live_entry_id,
            score=score,
            trace_id=traces.get(row.id),
        )
        selection.candidates.append(candidate)
        key = prompt_key(entry.input_prompt)
        if live_entry_id in excluded_ids or key in excluded_prompts:
            candidate.skipped = EVALUATION_ENTRY
        elif not (entry.input_prompt or "").strip():
            candidate.skipped = NO_PROMPT
        elif entry.file_ids:
            candidate.skipped = HAS_FILES
        elif row.execution_anomaly_kind:
            candidate.skipped = EXECUTION_ANOMALY
        elif score is None:
            candidate.skipped = NOT_SCORED
        elif score < min_score:
            candidate.skipped = BELOW_MIN_SCORE
        elif row.is_reused or candidate.trace_id is None:
            # A reused answer was not produced by this run: its trace is the source run's.
            candidate.skipped = NO_TRACE
        else:
            by_prompt.setdefault(key, []).append(candidate)

    kept = 0
    for group in by_prompt.values():
        group.sort(key=lambda c: -(c.score or 0.0))
        chosen: Candidate | None = None
        for candidate in group:
            if chosen is not None:
                candidate.skipped = BETTER_FOR_SAME_PROMPT
                continue
            if kept >= max_entries:
                candidate.skipped = OVER_LIMIT
                continue
            try:
                trajectory = await load_trajectory(db, candidate.trace_id)  # type: ignore[arg-type]
            except NoTrajectoryError as skip:
                candidate.skipped = skip.reason
                continue
            scored = await db.scalar(
                select(EvaluationResult.agent_output).where(EvaluationResult.id == candidate.result_id)
            )
            if not ends_on_scored_answer(trajectory, scored):
                candidate.skipped = ANSWER_NOT_SCORED
                continue
            candidate.trajectory = trajectory
            chosen = candidate
            kept += 1
    return selection


def preview(selection: Selection) -> dict[str, Any]:
    """What a build would write, for the page: kept first, then the rest, best scored first."""
    ordered = sorted(selection.candidates, key=lambda c: (c.skipped is not None, -(c.score or 0.0)))
    kept = selection.kept
    return {
        "family": selection.family,
        "metric_keys": selection.metric_keys,
        "judge_scored": selection.judge_scored,
        "results": len(selection.candidates),
        "kept": len(kept),
        "skipped": selection.skipped,
        "tool_names": sorted({name for c in kept for name in c.trajectory.tool_names}),  # type: ignore[union-attr]
        "longest_characters": max((c.trajectory.characters for c in kept), default=0),  # type: ignore[union-attr]
        "trajectories": [c.summary() for c in ordered[:MAX_PREVIEW]],
        "truncated": len(ordered) > MAX_PREVIEW,
    }


# ── Building the dataset ────────────────────────────────────────────────────


async def _version(db: AsyncSession, entry: DatasetVersionEntry | DatasetEntry) -> DatasetVersion | None:
    return await db.get(DatasetVersion, entry.version_id) if isinstance(entry, DatasetVersionEntry) else None


async def build_dataset(
    db: AsyncSession,
    selection: Selection,
    *,
    name: str,
    description: str | None,
    user_id: uuid.UUID | None,
    metric_key: str | None,
) -> Dataset:
    """Write the kept trajectories as a new dataset, one entry each, and cut its first version.

    An entry copies its source entry (prompt, expected answer, judge
    instructions, answer schema) and holds the run as its trajectory.
    Flushes; the caller commits.
    """
    kept = selection.kept
    if not kept:
        raise TrajectoryBuildError(
            "No trajectory to write: lower the minimum score, or see why each result is left out."
        )
    dataset = Dataset(
        user_id=user_id,
        name=name.strip()[:200],
        description=description,
        family=selection.family,
    )
    db.add(dataset)
    await db.flush()
    vocabulary: set[str] = set()
    versions: dict[uuid.UUID, DatasetVersion | None] = {}
    entries: list[DatasetEntry] = []
    for position, candidate in enumerate(kept):
        source = candidate.entry
        version_id = getattr(source, "version_id", None)
        if version_id is not None and version_id not in versions:
            versions[version_id] = await _version(db, source)
        version = versions.get(version_id) if version_id is not None else None
        if version is not None and version.label_vocabulary:
            vocabulary.update(version.label_vocabulary)
        entry = DatasetEntry(
            dataset_id=dataset.id,
            position=position,
            description=source.description,
            input_prompt=source.input_prompt,
            expected_answer=source.expected_answer,
            evaluation_prompt=source.evaluation_prompt,
            output_schema=source.output_schema or (version.output_schema if version is not None else None),
        )
        db.add(entry)
        entries.append(entry)
    await db.flush()
    for entry, candidate in zip(entries, kept, strict=True):
        trajectory = candidate.trajectory
        if trajectory is None:
            continue
        db.add(
            DatasetTrajectory(
                dataset_id=dataset.id,
                entry_id=entry.id,
                messages=trajectory.messages,
                tools=trajectory.tools,
                assistant_turns=trajectory.assistant_turns,
                tool_calls=len(trajectory.called),
                tool_names=trajectory.tool_names,
                characters=trajectory.characters,
                score=candidate.score,
                score_metric=metric_key,
                source_evaluation_id=candidate.evaluation_id,
                source_run_id=candidate.run_id,
                source_result_id=candidate.result_id,
                source_trace_id=candidate.trace_id,
                source_agent_id=candidate.agent_id,
                agent_name=(candidate.agent_name or "")[:255] or None,
                model=(candidate.model or "")[:255] or None,
            )
        )
    if selection.family == CLASSIFICATION and vocabulary:
        dataset.label_vocabulary = sorted(vocabulary)
    await bump_version(db, dataset, entries=entries)
    return dataset


# ── Reading them back ───────────────────────────────────────────────────────


async def dataset_trajectory_summary(db: AsyncSession, dataset_id: uuid.UUID) -> dict[str, Any]:
    """How many of a dataset's live entries hold a trajectory, and what those hold."""
    entries = await db.scalar(
        select(func.count()).select_from(DatasetEntry).where(DatasetEntry.dataset_id == dataset_id)
    )
    rows = (
        await db.execute(
            select(
                DatasetTrajectory.assistant_turns,
                DatasetTrajectory.tool_calls,
                DatasetTrajectory.tool_names,
                DatasetTrajectory.characters,
            )
            .join(DatasetEntry, DatasetEntry.id == DatasetTrajectory.entry_id)
            .where(DatasetTrajectory.dataset_id == dataset_id)
        )
    ).all()
    return {
        "entries": int(entries or 0),
        "trajectories": len(rows),
        "assistant_turns": sum(r.assistant_turns for r in rows),
        "tool_calls": sum(r.tool_calls for r in rows),
        "tool_names": sorted({name for r in rows for name in r.tool_names or []}),
        "longest_characters": max((r.characters for r in rows), default=0),
    }


async def frozen_trajectory_ids(db: AsyncSession, version_entry_ids: list[str]) -> dict[str, str]:
    """``{version entry id: trajectory id}`` of the frozen entries whose live entry holds a trajectory."""
    if not version_entry_ids:
        return {}
    rows = await db.execute(
        select(DatasetVersionEntry.id, DatasetTrajectory.id)
        .join(DatasetTrajectory, DatasetTrajectory.entry_id == DatasetVersionEntry.entry_id)
        .where(DatasetVersionEntry.id.in_([uuid.UUID(i) for i in version_entry_ids]))
        .order_by(DatasetTrajectory.created_at)
    )
    return {str(version_entry_id): str(trajectory_id) for version_entry_id, trajectory_id in rows.all()}


async def trajectory_rows(db: AsyncSession, trajectory_ids: list[str]) -> dict[str, dict[str, Any]]:
    """``{trajectory id: trainer row}`` of the trajectories still stored."""
    if not trajectory_ids:
        return {}
    rows = await db.execute(
        select(DatasetTrajectory.id, DatasetTrajectory.messages, DatasetTrajectory.tools).where(
            DatasetTrajectory.id.in_([uuid.UUID(i) for i in trajectory_ids])
        )
    )
    return {str(row_id): {"messages": messages, "tools": tools or []} for row_id, messages, tools in rows.all()}
