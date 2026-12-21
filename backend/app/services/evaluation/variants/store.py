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

"""Read and write an evaluation's variants (``evaluation_variants``).

A variant belongs to one agent the evaluation links. Its changes are checked
against the catalog and resolved against the agent before any write
(:func:`checked_variant`), its name is unique among the agent's variants and
never the reference's label. The rows follow the evaluation: same visibility,
same route gates, deleted with it, with the agent, or with the agent's link to
the evaluation (:func:`delete_agent_variants`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.agent_skill import AgentSkill
from app.models.evaluation import Evaluation, EvaluationAgent, EvaluationVariant
from app.models.prompt import Prompt
from app.services.evaluation.variants.ops import Change, ChangeRefusedError, check_changes, check_name, parse_target
from app.services.evaluation.variants.resolve import check_against_agent

# Enough for any sensitivity sweep a launch's execution cap lets run.
MAX_VARIANTS_PER_AGENT = 20


class VariantNotFoundError(LookupError):
    """The evaluation has no such variant."""


@dataclass(frozen=True)
class CheckedVariant:
    name: str
    changes: list[Change]

    @property
    def stored_changes(self) -> list[dict[str, object]]:
        return [change.as_dict() for change in self.changes]


def runs_llm_only(evaluation: Evaluation) -> bool:
    """Every stored mode but Full Loop runs as LLM Only (``Evaluation.execution_mode``)."""
    return evaluation.execution_mode != "full_loop"


async def _linked_agent(db: AsyncSession, evaluation_id: uuid.UUID, agent_id: uuid.UUID) -> Agent:
    agent = await db.scalar(
        select(Agent)
        .join(EvaluationAgent, EvaluationAgent.agent_id == Agent.id)
        .where(EvaluationAgent.evaluation_id == evaluation_id, Agent.id == agent_id)
    )
    if agent is None:
        raise ChangeRefusedError("The agent is not one of the evaluation's agents")
    return agent


async def lock_evaluation(db: AsyncSession, evaluation_id: uuid.UUID) -> None:
    """Lock the evaluation's row until the transaction ends: its variants are
    read, checked and written by one request at a time."""
    await db.execute(select(Evaluation.id).where(Evaluation.id == evaluation_id).with_for_update())


async def checked_variant(
    db: AsyncSession,
    evaluation: Evaluation,
    agent_id: uuid.UUID,
    *,
    name: str,
    changes: list[dict[str, object]],
    variant_id: uuid.UUID | None = None,
) -> CheckedVariant:
    """The variant *name* with *changes* on *agent_id*, checked, or :class:`ChangeRefusedError`.

    *variant_id* is the variant being edited, left out of the name check and of
    the per-agent count.
    """
    agent = await _linked_agent(db, evaluation.id, agent_id)
    checked_name = check_name(name)
    # Two requests at once never both pass the name check or the per-agent cap.
    await lock_evaluation(db, evaluation.id)
    siblings = select(EvaluationVariant).where(
        EvaluationVariant.evaluation_id == evaluation.id, EvaluationVariant.agent_id == agent_id
    )
    if variant_id is not None:
        siblings = siblings.where(EvaluationVariant.id != variant_id)
    others = list((await db.execute(siblings)).scalars())
    if any(other.name.casefold() == checked_name.casefold() for other in others):
        raise ChangeRefusedError(f"The agent already has a variant named '{checked_name}'")
    if variant_id is None and len(others) >= MAX_VARIANTS_PER_AGENT:
        raise ChangeRefusedError(f"An agent has at most {MAX_VARIANTS_PER_AGENT} variants in an evaluation")
    parsed = check_changes(changes, llm_only=runs_llm_only(evaluation))
    await check_against_agent(db, agent, parsed)
    return CheckedVariant(checked_name, parsed)


async def mode_error(db: AsyncSession, evaluation: Evaluation) -> str | None:
    """Why the evaluation's variants cannot run in its execution mode, or ``None``.

    Checked when the mode changes, as at save time: a variant LLM Only would not
    apply is refused, never silently ignored.
    """
    if not runs_llm_only(evaluation):
        return None
    for variant in await list_variants(db, evaluation.id):
        try:
            check_changes(list(variant.changes or []), llm_only=True)
        except ChangeRefusedError as exc:
            return f"The variant '{variant.name}' cannot run on an LLM Only evaluation: {exc}"
    return None


async def list_variants(db: AsyncSession, evaluation_id: uuid.UUID) -> list[EvaluationVariant]:
    return list(
        (
            await db.execute(
                select(EvaluationVariant)
                .where(EvaluationVariant.evaluation_id == evaluation_id)
                .order_by(EvaluationVariant.position, EvaluationVariant.created_at)
            )
        ).scalars()
    )


async def get_variant(db: AsyncSession, evaluation_id: uuid.UUID, variant_id: uuid.UUID) -> EvaluationVariant:
    variant = await db.scalar(
        select(EvaluationVariant).where(
            EvaluationVariant.evaluation_id == evaluation_id, EvaluationVariant.id == variant_id
        )
    )
    if variant is None:
        raise VariantNotFoundError(variant_id)
    return variant


async def next_position(db: AsyncSession, evaluation_id: uuid.UUID) -> int:
    last = await db.scalar(
        select(func.max(EvaluationVariant.position)).where(EvaluationVariant.evaluation_id == evaluation_id)
    )
    return 0 if last is None else int(last) + 1


async def delete_agent_variants(db: AsyncSession, evaluation_id: uuid.UUID, agent_id: uuid.UUID) -> None:
    """The agent's variants in the evaluation, deleted with its link: a link added back starts with none.

    Their runs keep their ``variant_snapshot``.
    """
    await db.execute(
        delete(EvaluationVariant).where(
            EvaluationVariant.evaluation_id == evaluation_id, EvaluationVariant.agent_id == agent_id
        )
    )


async def copy_variants(db: AsyncSession, source_id: uuid.UUID, target_id: uuid.UUID, created_by: uuid.UUID) -> None:
    """Every variant of *source_id* added to *target_id*, which links the same agents."""
    for variant in await list_variants(db, source_id):
        db.add(
            EvaluationVariant(
                evaluation_id=target_id,
                agent_id=variant.agent_id,
                name=variant.name,
                changes=list(variant.changes or []),
                enabled=variant.enabled,
                position=variant.position,
                created_by=created_by,
            )
        )


async def target_names(db: AsyncSession, variants: list[EvaluationVariant]) -> dict[str, str]:
    """The current name of every Prompt and skill the *variants* target, by target key."""
    ids: dict[str, set[uuid.UUID]] = {"prompt": set(), "skill": set()}
    for variant in variants:
        for change in variant.changes or []:
            try:
                target = parse_target(str(change.get("target")))
            except ChangeRefusedError:
                continue
            if target.element_id is not None and target.kind in ids:
                ids[target.kind].add(target.element_id)
    names: dict[str, str] = {}
    for kind, model in (("prompt", Prompt), ("skill", AgentSkill)):
        if ids[kind]:
            for row in await db.execute(select(model.id, model.name).where(model.id.in_(ids[kind]))):
                names[f"{kind}:{row.id}"] = row.name
    return names
