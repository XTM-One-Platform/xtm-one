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

"""A launch with variants and repeated trials (dev-docs/evaluation-variants.md, 6.2, D8, D9, D12).

:func:`plan_variant_launch` multiplies an ordinary launch's cells (agent x
model, flow, bare model x model): each agent's cell gets the reference plus
each of the agent's selected variants, and every cell runs *trials* times. A
flow or a bare model has no variant: it runs its trials as the reference. The
runs are ordered trial by trial, the cells of a trial in an order hashed from
the launch's seed, so the dispatcher, which claims runs by creation time,
spreads a provider slowdown over every variant alike (D9).

Every variant is checked again against its agent as it is now: a launch never
runs a variant its agent no longer accepts. Whatever refuses the launch is
listed in ``refusals``, before anything is written; the estimate serves the same
plan. A variant whose parameter a model does not take gets no run on that
model, listed in ``skipped`` (D3).
"""

from __future__ import annotations

import hashlib
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.llm.model_capabilities import omit_temperature, supported_effort
from app.models.agent import Agent
from app.models.evaluation import Evaluation, EvaluationVariant
from app.services.evaluation.launch import LaunchPlan, OrderedRun, launch_cells
from app.services.evaluation.placebo_arms import MAX_COMPARISON_EXECUTIONS, write_tool_sources
from app.services.evaluation.variants.ops import Change, ChangeRefusedError, check_changes
from app.services.evaluation.variants.store import list_variants, runs_llm_only

#: Trials of a launch that runs variants, unless the trigger names a number (D8).
DEFAULT_TRIALS_WITH_VARIANTS = 5

VariantSelection = Literal["enabled"] | list[str]


@dataclass
class VariantLaunch:
    """A launch with variants or trials as it would run now."""

    seed: str
    trials: int
    entries: int
    variants: list[EvaluationVariant] = field(default_factory=list)
    runs: list[OrderedRun] = field(default_factory=list)
    #: Agent name -> its tool sources, when the evaluation runs their calls unapproved.
    write_tool_sources: dict[str, list[str]] = field(default_factory=dict)
    refusals: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: The (variant, model) cells that get no run: ``{variant_id, model_id, reason}`` (D3).
    skipped: list[dict[str, str]] = field(default_factory=list)

    @property
    def executions(self) -> int:
        """Agent executions: every run executes every entry once."""
        return len(self.runs) * self.entries

    def waves(self, concurrency: int) -> int:
        """How many rounds of *concurrency* runs the launch takes: what scales its deadline (D12)."""
        return max(1, math.ceil(len(self.runs) / max(concurrency, 1)))


async def selected_variants(
    db: AsyncSession, evaluation: Evaluation, variants: VariantSelection
) -> tuple[list[EvaluationVariant], list[str]]:
    """The variants *variants* selects, in their order, and the refusals: an id that is not one of the evaluation's."""
    every = await list_variants(db, evaluation.id)
    if variants == "enabled":
        return [variant for variant in every if variant.enabled], []
    by_id = {str(variant.id): variant for variant in every}
    wanted = list(dict.fromkeys(str(variant_id).lower() for variant_id in variants))
    unknown = [variant_id for variant_id in wanted if variant_id not in by_id]
    if unknown:
        return [], [f"Not a variant of this evaluation: {', '.join(unknown)}"]
    return [variant for variant in every if str(variant.id) in wanted], []


def interleave(cells: Sequence[OrderedRun], *, trials: int, seed: str) -> list[OrderedRun]:
    """*cells* x *trials*, trial by trial, the cells of each trial in an order hashed from *seed*."""
    ordered: list[OrderedRun] = []
    for trial in range(trials):

        def rank(index: int, trial: int = trial) -> str:
            return hashlib.sha256(f"{seed}\x1f{trial}\x1f{index}".encode()).hexdigest()

        for index in sorted(range(len(cells)), key=rank):
            cell = cells[index]
            ordered.append(
                OrderedRun(
                    model_id=cell.model_id,
                    agent_id=cell.agent_id,
                    flow_id=cell.flow_id,
                    external_subject_id=cell.external_subject_id,
                    is_default_model=cell.is_default_model,
                    trial=trial,
                    columns=dict(cell.columns),
                )
            )
    return ordered


def model_skip_reason(changes: Sequence[Change], model_id: str) -> str | None:
    """Why a variant with *changes* measures nothing on *model_id*, or ``None`` when it runs there (D3).

    The provider drops a parameter the model does not take: a cell that runs
    the variant there would pay for the reference's answers again.
    """
    for change in changes:
        if change.op != "set":
            continue
        if change.target.kind == "temperature" and omit_temperature(model_id):
            return "The model takes no temperature"
        if change.target.kind == "reasoning_effort" and supported_effort(model_id, str(change.value)) is None:
            return "The model takes no reasoning effort"
    return None


async def plan_variant_launch(
    db: AsyncSession,
    evaluation: Evaluation,
    launch: LaunchPlan,
    *,
    variants: VariantSelection,
    trials: int | None,
    seed: str,
) -> VariantLaunch | None:
    """The variant launch of *launch*, or ``None`` when it runs no variant and one trial (an ordinary launch)."""
    from app.services.evaluation.variants.apply import resolve_snapshot
    from app.services.evaluation.variants.resolve import check_against_agent

    selected, refusals = await selected_variants(db, evaluation, variants)
    # A launch that names no number of trials: several with a variant, one without (D8).
    trials = trials if trials is not None else (DEFAULT_TRIALS_WITH_VARIANTS if selected else 1)
    if not selected and trials == 1 and not refusals:
        return None
    planned = VariantLaunch(seed=seed, trials=trials, entries=launch.entry_count, refusals=refusals)
    if (evaluation.trigger_config or {}).get("await_callback"):
        planned.refusals.append(
            "A launch with variants or several trials cannot wait for external callbacks: "
            "an external system would have to answer every variant and trial"
        )
    if evaluation.run_mode == "sequential":
        planned.warnings.append("sequential_run_mode")

    agents = (
        {agent.id: agent for agent in (await db.execute(select(Agent).where(Agent.id.in_(launch.agent_ids)))).scalars()}
        if launch.agent_ids
        else {}
    )
    snapshots: dict[uuid.UUID, dict[str, object]] = {}
    checked: dict[uuid.UUID, list[Change]] = {}
    for variant in selected:
        agent = agents.get(variant.agent_id)
        where = f"Variant '{variant.name}'"
        if agent is None or variant.agent_id in launch.skip_llm_agent_ids:
            reason = "its agent calls no model" if agent is not None else "its agent is not run by this launch"
            planned.refusals.append(f"{where}: {reason}")
            continue
        try:
            changes = check_changes(list(variant.changes or []), llm_only=runs_llm_only(evaluation))
            await check_against_agent(db, agent, changes)
        except ChangeRefusedError as refused:
            planned.refusals.append(f"{where} of agent '{agent.name}' no longer applies: {refused}")
            continue
        snapshots[variant.id] = await resolve_snapshot(db, variant)
        checked[variant.id] = changes
    planned.variants = [variant for variant in selected if variant.id in snapshots]

    cells: list[OrderedRun] = []
    for cell in launch_cells(launch):
        cells.append(cell)
        if cell.agent_id is None:
            continue
        for variant in planned.variants:
            if variant.agent_id != cell.agent_id:
                continue
            skip = model_skip_reason(checked[variant.id], cell.model_id)
            if skip is not None:
                planned.skipped.append({"variant_id": str(variant.id), "model_id": cell.model_id, "reason": skip})
                continue
            cells.append(
                OrderedRun(
                    model_id=cell.model_id,
                    agent_id=cell.agent_id,
                    is_default_model=cell.is_default_model,
                    columns={"variant_id": variant.id, "variant_snapshot": snapshots[variant.id]},
                )
            )
    planned.runs = interleave(cells, trials=trials, seed=seed)
    running = {cell.columns.get("variant_id") for cell in cells}
    planned.variants = [variant for variant in planned.variants if variant.id in running]

    if evaluation.execution_mode == "full_loop" and not evaluation.require_tool_approval:
        for agent in agents.values():
            if agent.id in launch.skip_llm_agent_ids:
                continue
            sources = write_tool_sources(agent)
            if sources:
                planned.write_tool_sources[agent.name] = sources
    if planned.executions > MAX_COMPARISON_EXECUTIONS:
        planned.refusals.append(
            f"This launch would run {planned.executions} agent executions "
            f"({len(planned.runs)} runs x {planned.entries} entries); the limit is {MAX_COMPARISON_EXECUTIONS}"
        )
    return planned
