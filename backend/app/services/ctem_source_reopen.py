# SPDX-License-Identifier: Apache-2.0

"""Reopen the case members a source close closed, once a sync lists their finding again (#6632).

A webhook source names the object it reopened (``ctem_case_loop.reopen_signal_members``, #4363). A sync only answers
what it lists now, so :func:`reopen_listed` finds, in a fixed number of statements whatever the size of the read, the
closed members whose finding is listed (or held, ``exposure_finding_holds``), and reopens them one by one: the cost
follows what changed, never the findings read.

Only a member whose newest close is a source close reopens. One closed by a person, an asset retirement, a rescope or
any other module stays closed, however often its source lists the finding.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from typing import Any

from sqlalchemy import String, and_, cast, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

#: Cases one statement of :func:`_source_closed` binds at most.
CASES_PER_STATEMENT = 1000
#: How the reason of a source close starts (``ctem_case_loop.close_signal_members``).
SOURCE_CLOSE = "closed at source"
_MEMBER_EVENTS = ("issue_closed", "issue_reopened")


def is_source_close(kind: str | None, actor: str | None, reason: str | None) -> bool:
    """Whether a member's newest close or reopen event is a source close (pure).

    Read from the event, not from the signal's ``closed_at_source`` mark: a member closed before that mark existed
    has none, and the mark of a member another module closed says nothing of that close.
    """
    from app.services.ctem_cases import SYSTEM_ACTOR

    return kind == "issue_closed" and actor == SYSTEM_ACTOR and str(reason or "").startswith(SOURCE_CLOSE)


async def _source_closed(db: AsyncSession, members: Collection[tuple[uuid.UUID, str]]) -> set[tuple[uuid.UUID, str]]:
    """Which ``(case id, member ref)`` of *members* a source close closed last."""
    refs = {ref for _case, ref in members}
    cases = sorted({case for case, _ref in members})
    out: set[tuple[uuid.UUID, str]] = set()
    for start in range(0, len(cases), CASES_PER_STATEMENT):
        found = await db.execute(
            select(
                CtemCaseEvent.case_id,
                CtemCaseEvent.issue,
                CtemCaseEvent.kind,
                CtemCaseEvent.actor,
                CtemCaseEvent.reason,
            )
            .where(
                CtemCaseEvent.case_id.in_(cases[start : start + CASES_PER_STATEMENT]),
                CtemCaseEvent.kind.in_(_MEMBER_EVENTS),
                CtemCaseEvent.issue.is_not(None),
            )
            .distinct(CtemCaseEvent.case_id, CtemCaseEvent.issue)
            .order_by(CtemCaseEvent.case_id, CtemCaseEvent.issue, CtemCaseEvent.at.desc())
        )
        out |= {
            (case, ref)
            for case, ref, kind, actor, reason in found.all()
            if ref in refs and is_source_close(kind, actor, reason)
        }
    return out


async def closed_by_source(db: AsyncSession, member: CtemCaseIssue) -> bool:
    """Whether the newest close of *member* is a source close."""
    key = (member.case_id, f"{member.source}:{member.external_id}")
    return key in await _source_closed(db, [key])


async def reopen_listed(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    listed: Collection[str],
    held: Collection[str] = (),
    events: Any = None,
) -> int:
    """Reopen the members a source close closed whose finding the read lists (*listed*) or holds; how many reopened.

    A signal still marked closed at source while its member stayed open (another finding folded into it was open)
    has its mark cleared here too, so the member never closes on a finding the source lists. The caller commits.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem_case_issue_fold import CLOSED_AT_SOURCE, FOLDED_INTO, SIGNAL_SOURCE

    member, own = aliased(CtemCaseIssue), aliased(CtemCaseIssue)
    folded = CtemSignal.decision[FOLDED_INTO].astext
    signal_id = cast(CtemSignal.id, String)
    has_own = select(own.id).where(
        own.case_id == CtemSignal.case_id, own.source == SIGNAL_SOURCE, own.external_id == signal_id
    )
    scope = (
        CtemSignal.organization_id == organization_id,
        CtemSignal.source_provider == provider,
        CtemSignal.case_id.is_not(None),
    )
    closed = await db.execute(
        select(CtemSignal.source_external_id, member.case_id, member.external_id)
        .join(
            member,
            and_(
                member.case_id == CtemSignal.case_id,
                member.source == SIGNAL_SOURCE,
                member.open.is_(False),
                or_(
                    member.external_id == signal_id,
                    literal(f"{SIGNAL_SOURCE}:") + member.external_id == folded,
                    # A signal the boot repair folded names no member: any closed member of its case may be its own.
                    and_(folded.is_(None), ~has_own.exists()),
                ),
            ),
        )
        .where(*scope)
    )
    marked = await db.execute(
        select(CtemSignal.source_external_id).where(*scope, CtemSignal.decision[CLOSED_AT_SOURCE].astext.is_not(None))
    )
    wanted = set(listed) | set(held)
    members = [(str(key), (case, f"{SIGNAL_SOURCE}:{ref}")) for key, case, ref in closed.all() if key in wanted]
    by_source = await _source_closed(db, {ref for _key, ref in members}) if members else set()
    keys = {key for key, ref in members if ref in by_source} | _in(marked.scalars().all(), wanted)
    reopened = 0
    for key in sorted(keys):
        note = f"{loop.REOPENED_AT_SOURCE}: {provider} lists {key} again"
        if key not in listed:
            note = f"reopened: {provider} no longer lists {key} but its device sent no newer data, so no fix is proven"
        reopened += await loop.reopen_signal_members(
            db,
            organization_id=organization_id,
            provider=provider,
            external_id=key,
            events=events,
            note=note,
            source_closed_only=True,
        )
    return reopened


def _in(keys: Iterable[Any], wanted: Collection[str]) -> set[str]:
    return {str(key) for key in keys if key in wanted}
