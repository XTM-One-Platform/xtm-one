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
from datetime import datetime
from typing import Any

from sqlalchemy import String, and_, cast, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

#: Cases or signals one statement of :func:`source_closed` binds at most.
CASES_PER_STATEMENT = 1000
#: How the reason of a source close starts (``ctem_case_loop.close_signal_members``).
SOURCE_CLOSE = "closed at source"
_MEMBER_EVENTS = ("issue_closed", "issue_reopened")


def is_source_close(
    kind: str | None, actor: str | None, reason: str | None, *, at: datetime | None = None, mark: Any = None
) -> bool:
    """Whether a member's newest close or reopen event is a source close (pure).

    Read from the event: a member closed before the signal's ``closed_at_source`` *mark* existed has none, and the mark
    of a member another module closed says nothing of that close. A source close that wrote its own evidence instead of
    the usual reason is told by the mark it left at the instant of the event, *at* (#6882). An archived asset is not
    one: its source stopped reading it, nothing says the finding is gone.
    """
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_case_asset_retire import ARCHIVED
    from app.services.ctem_cases import as_utc

    if kind != "issue_closed" or actor != SYSTEM_ACTOR:
        return False
    if (said := str(reason or "")).startswith(SOURCE_CLOSE):
        return True
    closed_at = as_utc(at)
    return bool(mark) and closed_at is not None and mark == closed_at.isoformat() and not said.startswith(ARCHIVED)


async def source_closed(db: AsyncSession, members: Collection[tuple[uuid.UUID, str]]) -> set[tuple[uuid.UUID, str]]:
    """Which ``(case id, member ref)`` of *members* a source close closed last."""
    wanted = set(members)
    cases = sorted({case for case, _ref in wanted})
    newest: dict[tuple[uuid.UUID, str], tuple[Any, ...]] = {}
    for start in range(0, len(cases), CASES_PER_STATEMENT):
        found = await db.execute(
            select(
                CtemCaseEvent.case_id,
                CtemCaseEvent.issue,
                CtemCaseEvent.kind,
                CtemCaseEvent.actor,
                CtemCaseEvent.reason,
                CtemCaseEvent.at,
            )
            .where(
                CtemCaseEvent.case_id.in_(cases[start : start + CASES_PER_STATEMENT]),
                CtemCaseEvent.kind.in_(_MEMBER_EVENTS),
                CtemCaseEvent.issue.is_not(None),
            )
            .distinct(CtemCaseEvent.case_id, CtemCaseEvent.issue)
            .order_by(CtemCaseEvent.case_id, CtemCaseEvent.issue, CtemCaseEvent.at.desc())
        )
        newest |= {(case, ref): tuple(said) for case, ref, *said in found.all() if (case, ref) in wanted}
    out = {key for key, (kind, actor, reason, _at) in newest.items() if is_source_close(kind, actor, reason)}
    marks = await _marks(db, {ref for _case, ref in newest.keys() - out})
    return out | {
        key
        for key, (kind, actor, reason, at) in newest.items()
        if is_source_close(kind, actor, reason, at=at, mark=marks.get(key[1]))
    }


async def _marks(db: AsyncSession, refs: Collection[str]) -> dict[str, str]:
    """The ``closed_at_source`` mark of the signals among the member *refs*, read by primary key."""
    from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
    from app.services.ctem_accepted_risks import person_id
    from app.services.ctem_case_issue_fold import SIGNAL_SOURCE

    ids = sorted({key for ref in refs if ref.startswith(f"{SIGNAL_SOURCE}:") and (key := person_id(ref[7:]))})
    out: dict[str, str] = {}
    for start in range(0, len(ids), CASES_PER_STATEMENT):
        mark = CtemSignal.decision[CLOSED_AT_SOURCE].astext
        wanted = CtemSignal.id.in_(ids[start : start + CASES_PER_STATEMENT])
        found = await db.execute(select(CtemSignal.id, mark).where(wanted, mark.is_not(None)))
        out |= {f"{SIGNAL_SOURCE}:{key}": said for key, said in found.all()}
    return out


async def closed_by_source(db: AsyncSession, member: CtemCaseIssue) -> bool:
    """Whether the newest close of *member* is a source close."""
    key = (member.case_id, f"{member.source}:{member.external_id}")
    return key in await source_closed(db, [key])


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
    from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
    from app.services.ctem_case_issue_fold import FOLDED_INTO, SIGNAL_SOURCE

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
    by_source = await source_closed(db, {ref for _key, ref in members}) if members else set()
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
