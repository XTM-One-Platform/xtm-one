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

"""A decision whose answer is held owes its person nothing while an agent can settle it (#7417).

The platform records an answer and holds it when the case changed after the card was filed (#6580): the
decision stays open with ``payload.answer.not_applied``. The case's loop then checks the case again, so every
waiting list (the bell, the counts, "Waiting for me", "Waiting for you") leaves the decision out.

That loop is an agent. While none may run (AI off, no Enterprise Edition), nobody but the person can end the
decision, so it stays in every list and its card says so. ``rescope_requested`` is never left out: the person
picks the new scope.

The rule is written once, here, in SQL. The lists filter on it and
:mod:`app.services.work_item_context` serves its value to the rows, the graph and the cards.
"""

from __future__ import annotations

from sqlalchemy import cast, false, func, or_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.json_sql import when_json_parseable
from app.services.ctem.decisions.decision_retarget import NOT_APPLIED_EVIDENCE, NOT_APPLIED_STALE

#: Why an answer is held with nothing left for the person to do.
HELD_REASONS = (NOT_APPLIED_EVIDENCE, NOT_APPLIED_STALE)


async def held_answers_wait(db: AsyncSession) -> bool:
    """Whether a held answer still waits for its person: no agent may run on this platform now."""
    from app.services import decision_ai_gate

    return await decision_ai_gate.platform_refusal(db) is not None


def answer_held_clause() -> ColumnElement[bool]:
    """SQL: the item's stored answer is held for one of :data:`HELD_REASONS`.

    Never NULL: a row without an answer, or whose payload PostgreSQL cannot parse, reads false.
    """
    from app.models.work_item import WorkItem

    reason = cast(WorkItem.payload, JSONB)["answer"]["not_applied"].astext
    return func.coalesce(when_json_parseable(WorkItem.payload, reason.in_(HELD_REASONS)), false())


def answer_recorded_clause(*, held_waits: bool) -> ColumnElement[bool]:
    """SQL: a person already answered the item and owes it nothing more, though it stays open.

    A ``keeps_waiting`` answer (#2500), or a held one unless *held_waits* (:func:`held_answers_wait`).
    """
    from app.services.work_item import answered_keeps_waiting_clause

    kept = answered_keeps_waiting_clause()
    return kept if held_waits else or_(kept, answer_held_clause())
