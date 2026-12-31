# SPDX-License-Identifier: Apache-2.0

"""Reopen the case members a source close closed, once a sync lists their finding again (#6632).

A webhook source names the object it reopened (``member_reopen.reopen_signal_members``, #4363). A sync only answers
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

from app.models.ctem_case import CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import signal_facts
from app.services.ctem.cases import member_reopen
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import advisory_members

#: How the reason of a member reopened on its device's silence reads, and the SQL pattern that finds it (#7453).
_UNPROVEN = "reopened: {provider} no longer lists {key} but its device sent no newer data, so no fix is proven"
UNPROVEN_LIKE = "reopened: % no longer lists %"


def reopened_unproven(reason: str | None) -> bool:
    """Whether *reason* is that of a reopening on silence (pure); a long key may have cut its end."""
    return str(reason or "").startswith("reopened: ") and " no longer lists " in str(reason)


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
    member, own = aliased(CtemCaseIssue), aliased(CtemCaseIssue)
    folded = CtemSignal.decision[advisory_members.FOLDED_INTO].astext
    signal_id = cast(CtemSignal.id, String)
    has_own = select(own.id).where(
        own.case_id == CtemSignal.case_id, own.source == close_reasons.SIGNAL_SOURCE, own.external_id == signal_id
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
                member.source == close_reasons.SIGNAL_SOURCE,
                member.open.is_(False),
                or_(
                    member.external_id == signal_id,
                    literal(f"{close_reasons.SIGNAL_SOURCE}:") + member.external_id == folded,
                    # A signal release 1.261228.1 folded names no member: any closed member of its case may be its own.
                    and_(folded.is_(None), ~has_own.exists()),
                ),
            ),
        )
        .where(*scope)
    )
    marked = await db.execute(
        select(CtemSignal.source_external_id).where(
            *scope, CtemSignal.decision[signal_facts.CLOSED_AT_SOURCE].astext.is_not(None)
        )
    )
    wanted = set(listed) | set(held)
    members = [
        (str(key), (case, f"{close_reasons.SIGNAL_SOURCE}:{ref}")) for key, case, ref in closed.all() if key in wanted
    ]
    by_source = await close_reasons.source_closed(db, {ref for _key, ref in members}) if members else set()
    keys = {key for key, ref in members if ref in by_source} | _in(marked.scalars().all(), wanted)
    reopened = 0
    for key in sorted(keys):
        note = f"{member_reopen.REOPENED_AT_SOURCE}: {provider} lists {key} again"
        if key not in listed:
            note = _UNPROVEN.format(provider=provider, key=key)
        reopened += await member_reopen.reopen_signal_members(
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
