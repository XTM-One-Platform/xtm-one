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

"""An evaluation's subject, agent, flow (#8257) or external subject (#2508), as the read paths name it.

A link (``EvaluationAgent``) and a run (``EvaluationRun``) carry exactly one of
``agent_id``, ``flow_id`` and ``external_subject_id``. These helpers are what
every reader keys and labels them by, so a flow or an external subject is never
read as an agent with no id.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from app.models.agent import Agent
from app.models.evaluation import (SUBJECT_AGENT, SUBJECT_EXTERNAL,
                                   SUBJECT_FLOW, EvaluationAgent,
                                   EvaluationExternalSubject)
from app.models.flow import Flow
from app.models.user import User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement


def link_of(row: Any) -> ColumnElement[bool]:
    """The clause matching the ``EvaluationAgent`` link of *row*'s subject."""
    if row.flow_id is not None:
        return EvaluationAgent.flow_id == row.flow_id
    if (external := external_subject_of(row)) is not None:
        return EvaluationAgent.external_subject_id == external
    return EvaluationAgent.agent_id == row.agent_id


def subject_id(row: Any) -> uuid.UUID | None:
    return row.flow_id or external_subject_of(row) or row.agent_id


def external_subject_of(row: Any) -> uuid.UUID | None:
    """*row*'s external subject (#2508), None for an agent or a flow, or a row read without one."""
    return getattr(row, "external_subject_id", None)


def subject_kind_of(row: Any) -> str:
    """``agent``, ``flow`` or ``external``, as ``EvaluationRun.subject_kind`` reads a stored row."""
    if row.flow_id is not None:
        return SUBJECT_FLOW
    if external_subject_of(row) is not None:
        return SUBJECT_EXTERNAL
    return SUBJECT_AGENT


@dataclass(frozen=True)
class SubjectLabel:
    name: str
    slug: str
    owner_name: str | None


async def subject_label(db: AsyncSession, row: Any) -> SubjectLabel | None:
    """The display name of *row*'s subject, its slug (agents only) and its owner's name.

    An external subject belongs to its evaluation: it has no owner of its own.
    """
    external_id = external_subject_of(row)
    if external_id is not None:
        name = await db.scalar(
            select(EvaluationExternalSubject.name).where(EvaluationExternalSubject.id == external_id)
        )
        return SubjectLabel(name or "", "", None) if name is not None else None
    if row.flow_id is not None:
        found = (
            await db.execute(
                select(Flow.name, User.full_name).outerjoin(User, User.id == Flow.user_id).where(Flow.id == row.flow_id)
            )
        ).one_or_none()
        return SubjectLabel(found[0] or "", "", found[1]) if found else None
    found = (
        await db.execute(
            select(Agent.name, Agent.slug, User.full_name)
            .outerjoin(User, User.id == Agent.user_id)
            .where(Agent.id == row.agent_id)
        )
    ).one_or_none()
    return SubjectLabel(found[0] or "", found[1] or "", found[2]) if found else None
