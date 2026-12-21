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

"""Which runs measure the agent as configured (dev-docs/evaluation-variants.md, D6, D10).

A placebo comparison's control arms, a variant's runs and the repeated trials of
a launch all run the agent, but none is one of its configurations over time:
counted with the others, a variant would rank as the agent, and the trials of
one launch would flood the leaders and the trends. Every read that ranks or
charts the agent's configurations takes :func:`reference_run`; the
cross-evaluation compare, which keeps a stored comparison's real arm,
:func:`configured_agent_run`. ``tests/test_evaluation_reference_runs.py`` fails
on a read that spells the placebo condition itself.

A **variant launch** runs at least one variant or more than one trial: none of
its runs reuses a stored answer, its reference included (D10).
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.evaluation import EvaluationRun


def reference_run() -> ColumnElement[bool]:
    """The agent as configured, first trial: no placebo comparison, no variant, ``trial_index`` 0."""
    return and_(
        EvaluationRun.placebo_comparison_id.is_(None),
        EvaluationRun.variant_id.is_(None),
        EvaluationRun.trial_index == 0,
    )


def outside_placebo_comparison() -> ColumnElement[bool]:
    """Every run but a stored placebo comparison's: the agent as configured and its variant launches, every trial.

    What the evaluation package carries (dev-docs/reference/evaluations.md §11): a
    variant's run and a trial carry their variant and trial index; a comparison's
    arms have no place in it.
    """
    return EvaluationRun.placebo_comparison_id.is_(None)


def configured_agent_run() -> ColumnElement[bool]:
    """The agent as configured, any trial, a stored placebo comparison's real arm included."""
    return and_(EvaluationRun.arm == "real", EvaluationRun.variant_id.is_(None))


def _variant_launch_member() -> ColumnElement[bool]:
    """A run that makes its launch a variant launch: a variant's, or a repeated trial outside a comparison."""
    return or_(
        EvaluationRun.variant_id.is_not(None),
        and_(EvaluationRun.trial_index > 0, EvaluationRun.placebo_comparison_id.is_(None)),
    )


def _makes_variant_launch(run: EvaluationRun) -> bool:
    return run.variant_id is not None or (run.trial_index > 0 and run.placebo_comparison_id is None)


async def any_in_variant_launch(db: AsyncSession, runs: Iterable[EvaluationRun]) -> bool:
    """Whether one of *runs* belongs to a variant launch: it is a variant's or a repeated
    trial, or its launch holds one (a run with no launch only by itself)."""
    runs = list(runs)
    if any(_makes_variant_launch(run) for run in runs):
        return True
    launched = [run for run in runs if run.launch_id is not None]
    if not launched:
        return False
    # Every run of a launch shares its evaluation: ``launch_id`` has no index, ``evaluation_id`` has one.
    member = await db.scalar(
        select(EvaluationRun.id)
        .where(
            EvaluationRun.evaluation_id.in_({run.evaluation_id for run in launched}),
            EvaluationRun.launch_id.in_({run.launch_id for run in launched}),
            _variant_launch_member(),
        )
        .limit(1)
    )
    return member is not None
