# SPDX-License-Identifier: Apache-2.0

"""Whether a source closed a member, and which findings it closed on every case that holds them."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CLOSED_STATES, OPEN_STATES, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.user import User
from app.services.ctem.assets import signal_facts
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import advisory_members


async def closed_by_source(db: AsyncSession, member: CtemCaseIssue) -> bool:
    """Whether the newest close of *member* is a source close."""
    key = (member.case_id, f"{member.source}:{member.external_id}")
    return key in await close_reasons.source_closed(db, [key])


async def closed_keys(db: AsyncSession, *, organization_id: uuid.UUID, provider: str, keys: Sequence[str]) -> set[str]:
    """The finding ids of *keys* their source closed on every case that holds one of their signals (#7453).

    One signal its source has not closed keeps the id out. So does an issue open again since a person reopened its case:
    the person's word is newer than the close, and only the rule of an open finding may close it. Four statements at
    most, whatever the number of *keys*.
    """
    mark = CtemSignal.decision[signal_facts.CLOSED_AT_SOURCE].astext
    folded = CtemSignal.decision[advisory_members.FOLDED_INTO].astext
    found = await db.execute(
        select(CtemSignal.source_external_id, CtemSignal.case_id, CtemSignal.id, mark, folded).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == provider,
            CtemSignal.source_external_id.in_(keys),
            CtemSignal.case_id.is_not(None),
        )
    )
    rows = [(str(k), c, i, closed, into) for k, c, i, closed, into in found.all() if c is not None]
    waiting = {key for key, _case, _id, closed_at, _into in rows if not closed_at}
    marked = [row for row in rows if row[0] not in waiting]
    reopened = await _reopened_by_a_person(db, {row[1] for row in marked})
    issues = await _issues(db, set(reopened))
    closes = await _newest_closes(db, set(reopened))
    for key, case_id, signal_id, _mark, into in marked:
        if (since := reopened.get(case_id)) is None:
            continue
        own = (case_id, f"{close_reasons.SIGNAL_SOURCE}:{signal_id}")
        ref = own if own in issues else (case_id, str(into or ""))
        closed_at = closes.get(ref)
        # An issue nobody can name counts as open.
        if issues.get(ref, True) and (closed_at is None or closed_at <= since):
            waiting.add(key)
    return {row[0] for row in marked} - waiting


async def _issues(db: AsyncSession, cases: set[uuid.UUID]) -> dict[tuple[uuid.UUID, str], bool]:
    """Whether each signal issue of *cases* is open."""
    if not cases:
        return {}
    issue = CtemCaseIssue
    found = await db.execute(
        select(issue.case_id, issue.external_id, issue.open).where(
            issue.case_id.in_(cases), issue.source == close_reasons.SIGNAL_SOURCE
        )
    )
    return {(case_id, f"{close_reasons.SIGNAL_SOURCE}:{ref}"): is_open for case_id, ref, is_open in found.all()}


async def _reopened_by_a_person(db: AsyncSession, cases: set[uuid.UUID]) -> dict[uuid.UUID, datetime]:
    """When a person last reopened each of *cases*, or an issue of it; a case nobody reopened is left out."""
    if not cases:
        return {}
    event = CtemCaseEvent
    case_moved = and_(event.kind == "state", event.from_value.in_(CLOSED_STATES), event.to_value.in_(OPEN_STATES))
    found = await db.execute(
        select(event.case_id, func.max(event.at))
        .where(
            event.case_id.in_(cases),
            or_(case_moved, event.kind == "issue_reopened"),
            event.actor.in_(select(cast(User.id, String))),
        )
        .group_by(event.case_id)
    )
    return {case_id: at for case_id, at in found.all()}


async def _newest_closes(db: AsyncSession, cases: set[uuid.UUID]) -> dict[tuple[uuid.UUID, str], datetime]:
    """When each issue of *cases* last closed."""
    if not cases:
        return {}
    event = CtemCaseEvent
    found = await db.execute(
        select(event.case_id, event.issue, func.max(event.at))
        .where(event.case_id.in_(cases), event.kind == "issue_closed")
        .group_by(event.case_id, event.issue)
    )
    return {(case_id, str(issue)): at for case_id, issue, at in found.all()}
