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

"""An evaluation package's variants (dev-docs/evaluation-variants.md, section 5; dev-docs/reference/evaluations.md §11).

The export writes every variant of the evaluation beside its agent's index in
the package, and a ``deleted`` entry for a variant that is gone but whose runs
the package carries: its runs stay apart from the reference and from each
other's. The import recreates the variants on the imported agents. A change
that names something of the exporting instance (a Prompt or a skill by id, a
persona version) cannot mean the same here and is dropped; so is a change the
imported agent refuses, as saving it would be refused. Each drop is said in
the import's warnings, and a variant left with no change is not created: its
runs keep their snapshot, readable, under an id of their own.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.evaluation import EvaluationRun, EvaluationVariant
from app.services.evaluation.variants.ops import Change, ChangeRefusedError, check_changes
from app.services.evaluation.variants.resolve import check_against_agent
from app.services.evaluation.variants.store import list_variants


class PackagedVariantLike(Protocol):
    index: int
    agent_index: int
    name: str
    changes: list[dict[str, object]]
    enabled: bool
    position: int | None
    deleted: bool


@dataclass
class ExportedVariants:
    """The package's ``variants`` and the index each exported run's variant takes."""

    entries: list[dict[str, object]] = field(default_factory=list)
    index_by_id: dict[uuid.UUID, int] = field(default_factory=dict)


@dataclass
class ImportedVariants:
    """The id each package variant takes here, and what the import dropped."""

    id_by_index: dict[int, uuid.UUID] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    created: int = 0


async def exported_variants(
    db: AsyncSession,
    evaluation_id: uuid.UUID,
    agent_index_by_id: Mapping[str, int],
    runs: Sequence[EvaluationRun],
) -> ExportedVariants:
    """The evaluation's variants as the package carries them, then the deleted ones *runs* ran."""
    exported = ExportedVariants()
    for variant in await list_variants(db, evaluation_id):
        agent_index = agent_index_by_id.get(str(variant.agent_id))
        if agent_index is None:
            continue
        exported.index_by_id[variant.id] = len(exported.entries)
        exported.entries.append(
            {
                "index": len(exported.entries),
                "agent_index": agent_index,
                "name": variant.name,
                "changes": list(variant.changes or []),
                "enabled": variant.enabled,
                "position": variant.position,
            }
        )
    for run in runs:
        agent_index = agent_index_by_id.get(str(run.agent_id))
        if run.variant_id is None or run.variant_id in exported.index_by_id or agent_index is None:
            continue
        exported.index_by_id[run.variant_id] = len(exported.entries)
        exported.entries.append(
            {
                "index": len(exported.entries),
                "agent_index": agent_index,
                "name": str((run.variant_snapshot or {}).get("name") or "Deleted variant"),
                "deleted": True,
            }
        )
    return exported


def _instance_bound(change: Change) -> str | None:
    """Why *change* cannot travel to another instance, or ``None`` when it means the same there."""
    if change.target.element_id is not None:
        return (
            f"it names a {'Prompt' if change.target.kind == 'prompt' else change.target.kind} of the exporting instance"
        )
    if change.target.kind == "persona" and change.op == "pin":
        return "it pins a persona version of the exporting instance"
    return None


def travelling_changes(changes: Iterable[Change]) -> tuple[list[Change], list[tuple[Change, str]]]:
    """*changes* split into those that mean the same on this instance and those dropped, with the reason."""
    kept: list[Change] = []
    dropped: list[tuple[Change, str]] = []
    for change in changes:
        reason = _instance_bound(change)
        if reason is None:
            kept.append(change)
        else:
            dropped.append((change, reason))
    return kept, dropped


async def import_variants(
    db: AsyncSession,
    *,
    evaluation_id: uuid.UUID,
    variants: Sequence[PackagedVariantLike],
    agent_ids_by_index: Mapping[int, uuid.UUID],
    llm_only: bool,
    created_by: uuid.UUID,
) -> ImportedVariants:
    """The package's *variants* recreated on the imported agents, each change checked against its agent.

    The package's shape is already checked (``EvaluationPackage``): names,
    counts and change lists hold.
    """
    imported = ImportedVariants()
    agent_ids = {agent_id for agent_id in agent_ids_by_index.values()}
    agents = (
        {agent.id: agent for agent in (await db.execute(select(Agent).where(Agent.id.in_(agent_ids)))).scalars()}
        if agent_ids
        else {}
    )
    for position, packaged in enumerate(sorted(variants, key=lambda item: item.index)):
        agent = agents.get(agent_ids_by_index.get(packaged.agent_index))  # type: ignore[arg-type]
        if agent is None:
            continue
        # The runs of a variant are told apart by its id, created here or not.
        variant_id = uuid.uuid4()
        imported.id_by_index[packaged.index] = variant_id
        if packaged.deleted:
            continue
        where = f"Variant '{packaged.name}' of agent '{agent.name}'"
        kept, dropped = travelling_changes(check_changes(packaged.changes, llm_only=llm_only))
        applying: list[Change] = []
        for change in kept:
            try:
                await check_against_agent(db, agent, [change])
            except ChangeRefusedError as refused:
                dropped.append((change, str(refused)))
                continue
            applying.append(change)
        imported.warnings.extend(
            f"{where}: change '{change.target.key}' was dropped: {reason}" for change, reason in dropped
        )
        if not applying:
            imported.warnings.append(f"{where} was not imported: none of its changes applies here")
            continue
        db.add(
            EvaluationVariant(
                id=variant_id,
                evaluation_id=evaluation_id,
                agent_id=agent.id,
                name=packaged.name.strip(),
                changes=[change.as_dict() for change in applying],
                enabled=packaged.enabled,
                position=packaged.position if packaged.position is not None else position,
                created_by=created_by,
            )
        )
        imported.created += 1
    return imported
