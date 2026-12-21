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

"""What every way of starting evaluation runs checks and records.

The Run button, the API and the ``trigger_evaluation`` agent tool, replay, bulk
"Re-run full", the schedule and a persona-improvement candidate all pass these
checks, so none of them starts a run another would refuse, and the schedule
records the same version snapshot as the Run button.

``enabled`` is not one of the checks: it pauses the automatic launches (the
schedule, on agent change) and never a run a person asks for.

On agent change creates no run yet: it stages an execution with none
to run. When it does, it creates them through :func:`plan_launch` and
:func:`add_launch_runs` like the schedule.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.dataset import Dataset, DatasetEntry, EvaluationDataset
from app.models.evaluation import (
    EXTERNAL_KIND_BARE_MODEL,
    Evaluation,
    EvaluationAgent,
    EvaluationExternalSubject,
    EvaluationPlaceboComparison,
    EvaluationRun,
)
from app.models.flow import Flow
from app.models.user import User
from app.services.evaluation.constants import MODEL_INDEPENDENT
from app.services.evaluation.fanout import evaluation_has_runs, resolve_effective_models
from app.services.evaluation.metric_package import family_is_valid
from app.services.evaluation.resume_secret import callback_unreachable

if TYPE_CHECKING:
    from app.llm.provider_access import ProviderRouting
    from app.services.evaluation.placebo_arms import PlannedRun


class LaunchRefusedError(Exception):
    """A launch that may not create runs: the reason, and the HTTP status a request gets."""

    def __init__(self, detail: str, *, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def family_gate_error(family: str | None) -> str | None:
    """Why *family* cannot score, or ``None``: an unknown family.

    Every known family computes package metrics, so a known family yields
    a quality signal, Judge on or off. A ``None`` family passes here: it is allowed
    on write and refused at launch by :func:`check_family`.
    """
    if family is not None and not family_is_valid(family):
        return f"Unknown evaluation family: {family}"
    return None


def check_family(evaluation: object) -> None:
    """Refuse an evaluation with no family, or an unknown one.

    There is no default family.
    """
    family = getattr(evaluation, "family", None)
    if not family:
        raise LaunchRefusedError(
            "This evaluation has no output family set. Select an evaluation family before running it."
        )
    error = family_gate_error(family)
    if error is not None:
        raise LaunchRefusedError(error)


def check_callback_secret(evaluation: object) -> None:
    """Refuse callback mode with no resume secret.

    No callback could resume its entries: each would park until its callback
    timeout, after the agent's first turn ran. A rescore calls no agent and
    skips this check.
    """
    if callback_unreachable(getattr(evaluation, "trigger_config", None)):
        raise LaunchRefusedError(
            "Callback mode needs a resume secret: set trigger_config.resume_secret before running this evaluation."
        )


async def check_dataset_families(db: AsyncSession, evaluation: Evaluation) -> None:
    """Refuse a launch while a linked dataset has no family, naming each one."""
    rows = (
        await db.execute(
            select(Dataset.id, Dataset.name)
            .join(EvaluationDataset, EvaluationDataset.dataset_id == Dataset.id)
            .where(
                EvaluationDataset.evaluation_id == evaluation.id,
                Dataset.family.is_(None),
            )
        )
    ).all()
    offenders = [f"{row.name} ({row.id})" for row in rows]
    if offenders:
        raise LaunchRefusedError(
            "The following linked dataset(s) have no family set and must be fixed "
            f"before this evaluation can run: {', '.join(offenders)}"
        )


async def check_no_training_datasets(db: AsyncSession, evaluation: Evaluation) -> None:
    """Refuse a launch on a dataset built from agent runs for training (409), naming each.

    Linking refuses one; this catches a link made before that rule
    (``training.dataset_use``).
    """
    from app.services.evaluation.training.dataset_use import evaluation_training_datasets, refusal

    if (reason := refusal(await evaluation_training_datasets(db, evaluation.id))) is not None:
        raise LaunchRefusedError(reason, status_code=409)


#: Why an evaluation whose owner lost the right to run it does not launch.
OWNER_CANNOT_RUN = (
    "This evaluation's owner is no longer an active administrator, so it does not run. Copy it to run it as yourself."
)


#: Why an evaluation running an agent or flow its owner cannot see does not
#: launch; :func:`subject_not_visible` names them after it.
SUBJECT_NOT_VISIBLE = (
    "This evaluation's owner can no longer see every agent or flow it runs: an evaluation runs only "
    "its owner's own, those shared with them and company-managed ones. Remove the others from it, "
    "or ask their owners to share them."
)


SubjectKind = Literal["agent", "flow"]


@dataclass(frozen=True)
class HiddenSubject:
    """An agent or flow outside someone's three tiers: its *kind* and how it is named."""

    kind: SubjectKind
    label: str


def name_hidden_subjects(subjects: Sequence[HiddenSubject]) -> str:
    """*subjects* as the refusal messages name them."""
    return ", ".join(subject.label for subject in subjects)


def subject_not_visible(subjects: Sequence[HiddenSubject]) -> str:
    """:data:`SUBJECT_NOT_VISIBLE`, naming the agents and flows its owner cannot see."""
    if not subjects:
        return SUBJECT_NOT_VISIBLE
    return f"{SUBJECT_NOT_VISIBLE} Not visible to its owner: {name_hidden_subjects(subjects)}."


async def hidden_subjects(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    agent_ids: Iterable[uuid.UUID] = (),
    flow_ids: Iterable[uuid.UUID] = (),
    group_ids: list[str] | None = None,
) -> list[HiddenSubject]:
    """The agents and flows among these that are outside
    *user_id*'s three tiers, agents first, each in name order and then the
    count of those deleted since; empty when all are in them.

    No admin bypass: evaluating an agent acts with what it carries, which its
    owner lends by sharing it, so an administrator evaluates the ones shared
    with them like anyone else uses them. *group_ids*, when the caller has
    them, saves reading them again.
    """
    from app.api.v1.helpers import get_user_group_ids, user_visible_filter

    subjects: tuple[tuple[type[Agent] | type[Flow], SubjectKind, set[uuid.UUID]], ...] = (
        (Agent, "agent", set(agent_ids)),
        (Flow, "flow", set(flow_ids)),
    )
    hidden: list[HiddenSubject] = []
    for model, kind, ids in subjects:
        if not ids:
            continue
        if group_ids is None:
            group_ids = await get_user_group_ids(db, user_id)
        visible = set(
            (
                await db.execute(
                    select(model.id).where(model.id.in_(ids), user_visible_filter(model, user_id, group_ids))
                )
            )
            .scalars()
            .all()
        )
        hidden_ids = ids - visible
        if not hidden_ids:
            continue
        rows = (await db.execute(select(model.id, model.name).where(model.id.in_(hidden_ids)))).all()
        hidden += [HiddenSubject(kind, label) for label in sorted(f"{kind} '{row.name}'" for row in rows)]
        if deleted := len(hidden_ids) - len(rows):
            hidden.append(HiddenSubject(kind, f"{deleted} {kind}(s)"))
    return hidden


async def owner_refusal(db: AsyncSession, evaluation: Evaluation, *, run: EvaluationRun | None = None) -> str | None:
    """Why *evaluation*'s owner may not run it now, or ``None``.

    Its runs act as its owner, whoever starts them (a schedule, an approval,
    another admin's trigger, a replay): an owner demoted or deactivated since,
    or one who no longer sees what it runs, stops them. At launch every agent
    and flow it links is checked; when a *run* starts or resumes (a callback
    included), that run's own agent or flow, so unsharing one subject stops
    its runs and leaves the others' running. An ownerless evaluation
    (Platform Health's, behind its own consent gate) has no owner to check.
    """
    owner_id = getattr(evaluation, "user_id", None)
    if owner_id is None:
        return None
    owner = (await db.execute(select(User.role, User.is_active).where(User.id == owner_id))).one_or_none()
    if owner is None or owner.role != "admin" or not owner.is_active:
        return OWNER_CANNOT_RUN
    if run is not None:
        agent_ids = [run.agent_id] if run.agent_id is not None else []
        flow_ids = [run.flow_id] if run.flow_id is not None else []
    else:
        links = (
            await db.execute(
                select(EvaluationAgent.agent_id, EvaluationAgent.flow_id).where(
                    EvaluationAgent.evaluation_id == evaluation.id
                )
            )
        ).all()
        agent_ids = [link.agent_id for link in links if link.agent_id is not None]
        flow_ids = [link.flow_id for link in links if link.flow_id is not None]
    names = await hidden_subjects(db, owner_id, agent_ids=agent_ids, flow_ids=flow_ids)
    return subject_not_visible(names) if names else None


async def check_runs_subjects_visible(db: AsyncSession, evaluation: Evaluation, runs: Iterable[Any]) -> None:
    """Refuse (409) a launch that copies *runs* (a replay, a re-run from runs)
    when the evaluation's owner cannot see one of their agents or flows: a
    past run may name a subject the evaluation no longer links."""
    owner_id = getattr(evaluation, "user_id", None)
    if owner_id is None:
        return
    runs = list(runs)
    names = await hidden_subjects(
        db,
        owner_id,
        agent_ids={r.agent_id for r in runs if getattr(r, "agent_id", None) is not None},
        flow_ids={r.flow_id for r in runs if getattr(r, "flow_id", None) is not None},
    )
    if names:
        raise LaunchRefusedError(subject_not_visible(names), status_code=409)


async def check_owner_may_run(db: AsyncSession, evaluation: Evaluation) -> None:
    """Refuse a launch :func:`owner_refusal` refuses (409)."""
    if (reason := await owner_refusal(db, evaluation)) is not None:
        raise LaunchRefusedError(reason, status_code=409)


async def check_launchable(db: AsyncSession, evaluation: Evaluation) -> None:
    """The checks every launch that runs an agent passes: an owner who may run it,
    family, callback secret, dataset families, no dataset for training only."""
    await check_owner_may_run(db, evaluation)
    check_family(evaluation)
    check_callback_secret(evaluation)
    await check_dataset_families(db, evaluation)
    await check_no_training_datasets(db, evaluation)


async def check_models_served(
    db: AsyncSession,
    evaluation: Evaluation,
    model_ids: Iterable[str],
    *,
    routing: ProviderRouting | None = None,
) -> None:
    """Refuse up front a model no provider of the owner offers, as a 422 naming each.

    The caller leaves out an agent's own default model and a model-independent
    agent's run, which the engine does not check either. *routing* is the
    owner's, when the caller already read it. Saving an evaluation refuses the
    models it adds the same way.
    """
    from app.services.evaluation_engine import unavailable_model_message, unserved_model_ids

    unavailable = await unserved_model_ids(db, evaluation, model_ids, routing=routing)
    if unavailable:
        raise LaunchRefusedError(unavailable_model_message(unavailable), status_code=422)


async def check_runs_served(
    db: AsyncSession,
    evaluation: Evaluation,
    runs: Iterable[tuple[uuid.UUID | None, str, bool]],
) -> None:
    """:func:`check_models_served` for runs given as ``(subject_id, model_id, is_default_model)``.

    *subject_id* is the run's agent or external subject (#2508), None for a
    flow subject's run (#8257), whose models are per node and never checked.
    Checks neither a default model (an agent's own, or one a bare model took
    from the agents) nor a model-independent (``skip_llm``) agent's run, as the
    engine does not when the run starts.
    """
    pending = [
        (agent_id, model_id) for agent_id, model_id, is_default in runs if not is_default and agent_id is not None
    ]
    if not pending:
        return
    model_independent = set(
        (
            await db.execute(
                select(Agent.id).where(
                    Agent.id.in_({agent_id for agent_id, _ in pending}),
                    Agent.skip_llm.is_(True),
                )
            )
        ).scalars()
    )
    await check_models_served(
        db,
        evaluation,
        (model_id for agent_id, model_id in pending if agent_id not in model_independent),
    )


@dataclass(slots=True)
class LaunchPlan:
    """The runs a launch creates: per agent, its default model and its models; one per flow;
    per bare model, one per model."""

    agent_ids: list[uuid.UUID]
    skip_llm_agent_ids: set[uuid.UUID]
    agent_model_map: dict[uuid.UUID, tuple[str | None, list[str]]]
    entry_count: int
    #: The flow subjects (#8257), each one run on ``MODEL_INDEPENDENT``.
    flow_ids: list[uuid.UUID] = field(default_factory=list)
    #: The external subjects (#2508), each one run per model of ``external_models``.
    external_subject_ids: list[uuid.UUID] = field(default_factory=list)
    #: ``(model_id, is_default_model)``: the launch's models, then the agents'
    #: default models a bare model also runs on, so each agent's run reads beside
    #: the same model bare.
    external_models: list[tuple[str, bool]] = field(default_factory=list)


async def plan_launch(
    db: AsyncSession,
    evaluation: Evaluation,
    *,
    model_ids: list[str],
    use_default: bool,
    routing: ProviderRouting | None = None,
) -> LaunchPlan:
    """Each agent's models for a launch on *model_ids*, plus its own model when *use_default*.

    Refuses a launch with no subject, no model for its agents, no entry or a
    model no provider of the owner offers, before any run exists. A flow
    subject (#8257) needs no model: it runs once, on its nodes' own models. A
    bare model (#2508) runs on *model_ids* and, when *use_default*, on each
    agent's default model; with neither, on the platform default.
    """
    links = (
        await db.execute(
            select(EvaluationAgent.agent_id, EvaluationAgent.flow_id, EvaluationAgent.external_subject_id).where(
                EvaluationAgent.evaluation_id == evaluation.id
            )
        )
    ).all()
    agent_ids = [link.agent_id for link in links if link.agent_id is not None]
    flow_ids = [link.flow_id for link in links if link.flow_id is not None]
    linked_external = [link.external_subject_id for link in links if link.external_subject_id is not None]
    # Imported answers are never run: each import is a run of its own.
    external_subject_ids = (
        list(
            (
                await db.execute(
                    select(EvaluationExternalSubject.id).where(
                        EvaluationExternalSubject.id.in_(linked_external),
                        EvaluationExternalSubject.kind == EXTERNAL_KIND_BARE_MODEL,
                    )
                )
            ).scalars()
        )
        if linked_external
        else []
    )
    if not agent_ids and not flow_ids and not external_subject_ids:
        if linked_external:
            raise LaunchRefusedError("Nothing to run: imported answers are scored when they are imported.")
        raise LaunchRefusedError("No agents in this evaluation")
    if agent_ids and not use_default and not model_ids:
        raise LaunchRefusedError("No models configured")

    entry_count = (
        await db.scalar(
            select(func.count(DatasetEntry.id))
            .join(EvaluationDataset, EvaluationDataset.dataset_id == DatasetEntry.dataset_id)
            .where(EvaluationDataset.evaluation_id == evaluation.id)
        )
    ) or 0
    if entry_count == 0:
        raise LaunchRefusedError("No dataset entries")

    agent_model_map: dict[uuid.UUID, tuple[str | None, list[str]]] = {}
    if use_default:
        from app.llm.agent_model import agent_model_selection
        from app.llm.router import get_platform_default_model

        agent_rows = await db.execute(
            select(Agent.id, Agent.llm_model, Agent.llm_model_source).where(Agent.id.in_(agent_ids))
        )
        platform_default = await get_platform_default_model(db)
        for row in agent_rows.all():
            # The routing model for an agent that runs on it.
            default_model = (await agent_model_selection(db, row)).model or platform_default
            models = [default_model] if default_model else []
            models += [mid for mid in model_ids if mid not in models]
            agent_model_map[row.id] = (default_model, models)
    else:
        agent_model_map = {aid: (None, list(model_ids)) for aid in agent_ids}

    # A model-independent agent collapses to one run on no model.
    skip_llm_agent_ids = set(
        (await db.execute(select(Agent.id).where(Agent.id.in_(agent_ids), Agent.skip_llm.is_(True)))).scalars()
    )
    if agent_ids and not evaluation_has_runs(agent_ids, skip_llm_agent_ids, agent_model_map):
        raise LaunchRefusedError("No models could be resolved")

    external_models: list[tuple[str, bool]] = []
    if external_subject_ids:
        external_models = [(mid, False) for mid in dict.fromkeys(model_ids)]
        if use_default:
            listed = set(model_ids)
            defaults = dict.fromkeys(
                default_mid
                for aid, (default_mid, _) in agent_model_map.items()
                if default_mid and aid not in skip_llm_agent_ids and default_mid not in listed
            )
            external_models += [(mid, True) for mid in defaults]
            if not external_models:
                from app.llm.router import get_platform_default_model

                platform_default = await get_platform_default_model(db)
                if platform_default:
                    external_models = [(platform_default, True)]
        if not external_models:
            raise LaunchRefusedError("No models configured")

    await check_models_served(
        db,
        evaluation,
        (
            mid
            for aid, (default_mid, models) in agent_model_map.items()
            if aid not in skip_llm_agent_ids
            for mid in models
            if mid != default_mid
        ),
        routing=routing,
    )
    await check_models_served(
        db, evaluation, (mid for mid, is_default in external_models if not is_default), routing=routing
    )
    return LaunchPlan(
        agent_ids,
        skip_llm_agent_ids,
        agent_model_map,
        entry_count,
        flow_ids,
        external_subject_ids,
        external_models,
    )


def active_model_ids(evaluation: Evaluation) -> list[str]:
    """The evaluation's extra models a launch runs: every one not disabled (FR-017)."""
    disabled = set(evaluation.disabled_model_ids or [])
    return [mid for mid in (evaluation.model_ids or []) if mid not in disabled]


@dataclass(frozen=True, slots=True)
class OrderedRun:
    """One run a launch creates, in the order it is created.

    One subject: an agent, a flow or a bare model. ``is_default_model``
    ``None`` on an agent's run is read from the plan's default models.
    ``columns`` holds the run's own columns: a variant's, a placebo arm's.
    """

    model_id: str
    agent_id: uuid.UUID | None = None
    flow_id: uuid.UUID | None = None
    external_subject_id: uuid.UUID | None = None
    is_default_model: bool | None = None
    trial: int = 0
    columns: dict[str, object] = field(default_factory=dict)


def agent_default_models(plan: LaunchPlan) -> dict[uuid.UUID, str | None]:
    """Each agent's default model in *plan*, which its run on that model is marked with."""
    return {
        agent_id: resolve_effective_models(agent_id, plan.skip_llm_agent_ids, model_list, default_mid)[1]
        for agent_id, (default_mid, model_list) in (
            (aid, plan.agent_model_map.get(aid, (None, []))) for aid in plan.agent_ids
        )
    }


def launch_cells(plan: LaunchPlan) -> list[OrderedRun]:
    """The runs of *plan* as an ordinary launch creates them: per agent each of its
    models, one run per flow on ``MODEL_INDEPENDENT``, per bare model each of
    ``plan.external_models``. A variant launch repeats these cells (#6193)."""
    cells: list[OrderedRun] = []
    for agent_id in plan.agent_ids:
        default_mid, model_list = plan.agent_model_map.get(agent_id, (None, []))
        models, _ = resolve_effective_models(agent_id, plan.skip_llm_agent_ids, model_list, default_mid)
        cells.extend(OrderedRun(model_id=model_id, agent_id=agent_id) for model_id in models)
    cells.extend(
        OrderedRun(model_id=MODEL_INDEPENDENT, flow_id=flow_id, is_default_model=False) for flow_id in plan.flow_ids
    )
    cells.extend(
        OrderedRun(model_id=model_id, external_subject_id=external_subject_id, is_default_model=is_default)
        for external_subject_id in plan.external_subject_ids
        for model_id, is_default in plan.external_models
    )
    return cells


def placebo_ordered_runs(
    plan: LaunchPlan, comparison: EvaluationPlaceboComparison, planned: Sequence[PlannedRun]
) -> list[OrderedRun]:
    """A placebo comparison's planned arms x trials as the runs :func:`add_launch_runs` creates.

    A placebo replaces part of an agent's configuration: a launch with a flow
    (#8257) or a bare model (#2508) is refused.
    """
    if plan.flow_ids or plan.external_subject_ids:
        raise LaunchRefusedError("A placebo comparison applies to agents only.")
    return [
        OrderedRun(
            model_id=planned_run.model_id,
            agent_id=uuid.UUID(planned_run.agent_id),
            trial=planned_run.trial,
            columns={
                "arm": planned_run.arm,
                "placebo_target": planned_run.target,
                "placebo_comparison_id": comparison.id,
            },
        )
        for planned_run in planned
    ]


async def add_launch_runs(
    db: AsyncSession,
    evaluation: Evaluation,
    plan: LaunchPlan,
    *,
    trigger_reason: str,
    owner_execution_id: uuid.UUID,
    tags: dict[str, str] | None = None,
    ordered: Sequence[OrderedRun] | None = None,
) -> list[EvaluationRun]:
    """Add one pending run per run of *plan*, with its version snapshot and pinned datasets.

    The snapshot holds the persona, prompt, config and skill versions, so a
    replay grades the same prompt; it is resolved once per agent, so every run
    of the launch runs the same versions (dev-docs/evaluation-variants.md, D9).
    Each run is owned by *owner_execution_id*, the execution the caller staged
    in this transaction. Nothing is committed.

    Without *ordered*, the runs are :func:`launch_cells`. With it (a placebo
    comparison's arms or a variant launch's runs), they are created in its
    order, a microsecond apart: the dispatcher claims runs by creation time, so
    every arm or variant meets the same provider conditions.

    A flow run (#8257) is stamped with the flow's version, which the run stamps
    again when it starts. Every run of the call shares one ``launch_id``: one
    call is one launch.
    """
    from app.services.agent_version_snapshots import resolve_agent_version_snapshots
    from app.services.evaluation import dataset_versioning

    snapshots = await resolve_agent_version_snapshots(db, plan.agent_ids)
    pinned = await dataset_versioning.pin_evaluation_versions(db, evaluation.id)
    defaults = agent_default_models(plan)
    cells = list(ordered) if ordered is not None else launch_cells(plan)
    flow_ids = {cell.flow_id for cell in cells if cell.flow_id is not None}
    flow_versions = (
        dict((await db.execute(select(Flow.id, Flow.version_number).where(Flow.id.in_(flow_ids)))).tuples().all())
        if flow_ids
        else {}
    )
    launch_id = uuid.uuid4()
    started = datetime.now(UTC)
    runs: list[EvaluationRun] = []
    for index, cell in enumerate(cells):
        subject: dict[str, object]
        if cell.agent_id is not None:
            persona_version, prompt_versions, config_versions, skill_versions = snapshots.get(
                cell.agent_id, (None, None, None, None)
            )
            subject = {
                "agent_id": cell.agent_id,
                "persona_version_number": persona_version,
                "prompt_versions": prompt_versions,
                "agent_config_versions": config_versions,
                "skill_versions": skill_versions,
            }
            is_default = (
                cell.is_default_model
                if cell.is_default_model is not None
                else cell.model_id == defaults.get(cell.agent_id)
            )
        elif cell.flow_id is not None:
            subject = {"flow_id": cell.flow_id, "flow_version_number": flow_versions.get(cell.flow_id)}
            is_default = False
        else:
            subject = {"external_subject_id": cell.external_subject_id}
            is_default = bool(cell.is_default_model)
        run = EvaluationRun(
            evaluation_id=evaluation.id,
            model_id=cell.model_id,
            is_default_model=is_default,
            status="pending",
            trigger_reason=trigger_reason,
            total_entries=plan.entry_count,
            pinned_dataset_versions=pinned or None,
            tags=dict(tags) if tags else None,
            owner_execution_id=owner_execution_id,
            launch_id=launch_id,
            trial_index=cell.trial,
            **subject,
            **cell.columns,
            **({"created_at": started + timedelta(microseconds=index)} if ordered is not None else {}),
        )
        db.add(run)
        runs.append(run)
    return runs
