# SPDX-License-Identifier: Apache-2.0

"""#6301: one case issue per CVE x asset, at the join and at a source close.

A case groups its source issues as ``signal`` members (``ctem_case_issues``), one row per member signal,
each with a ``signal`` history row ("A signal joined the case"). Before this change a further signal
about a CVE the case already held on the same assets (a vendor listing one OpenCTI Software per hardware
SKU, a re-sighting under another key) added one more identical row and one more history row: 187 issue
rows and 561 history rows for one CVE on one production case.

The identity of a member is :func:`~app.services.ctem.scoping.advisory_members.member_identity`: its source, the CVEs it names and the inventory
assets its decision matched (``primary_assets.decision_assets``). Two members with one identity
are one issue of the case. #6688: a signal whose source names its device by id is compared by the inventory asset of
that id, never by a name two devices may share: the two records of one computer are one issue, two computers of one
name are two. An id the inventory does not hold is compared as it is: two issues rather than a guess.

- **At the join** (:func:`~app.services.ctem.scoping.advisory_members.open_member_like`, :func:`~app.services.ctem.scoping.advisory_members.fold_into_member`, called by
  ``case_join.link_signal``): a signal whose identity an open member of the case already has folds into
  that member as a sighting: the member's evidence merged (every product kept), its ``seen_count``
  summed and ``last_seen_at`` widened. The signal is linked to the case (``case_id``, ``case_opened``,
  ``decision.folded_into_member``) but adds no issue row and no history row. A signal that names no CVE
  is compared by its advisory (#6580, :func:`~app.services.ctem.scoping.advisory_members.advisory_identity`): the same GHSA id, package, installed
  version, repository, file **and** source entry (:data:`~app.services.ctem.scoping.advisory_members.SOURCE_ENTRY_EVIDENCE`: the source's own id of the
  scanned repository or branch). An entry that differs or is not known folds nothing: two branches of one
  repository are two findings.
- **At a source close** (:func:`mark_source_state`, :func:`member_of`, :func:`open_at_source`, #6580): a
  member closes only once it and every signal folded into it closed at source.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import advisory_members


def mark_source_state(signal: CtemSignal, *, closed_at: datetime | None, state: str = "fixed") -> None:
    """Record on *signal* that its source closed it, or (``None``) reopened it (#6580).

    A reopening is stored as a null, not as an absent key: absent means never recorded (:func:`open_at_source`).
    #6858: *state* says what it became there; anything but ``fixed`` is kept (:func:`~app.services.ctem.risks.close_reasons.ended_unfixed`).
    """
    decision = dict(signal.decision) if isinstance(signal.decision, dict) else {}
    decision[CLOSED_AT_SOURCE] = closed_at.isoformat() if closed_at is not None else None
    decision.pop(close_reasons.ENDED_AS, None)
    if closed_at is not None and state != "fixed":
        decision[close_reasons.ENDED_AS] = state
    signal.decision = decision


async def case_ended_unfixed(db: AsyncSession, case_id: uuid.UUID) -> str:
    """``ignored`` or ``deleted`` when a source closed a signal of the case that way, else ``""`` (#6858)."""
    ended = CtemSignal.decision[close_reasons.ENDED_AS].astext
    found = await db.execute(select(ended).where(CtemSignal.case_id == case_id, ended.is_not(None)))
    states = set(found.scalars())
    return next((state for state in ("ignored", "deleted") if state in states), "")


async def _row_of(db: AsyncSession, case_id: uuid.UUID, external_id: str) -> CtemCaseIssue | None:
    return (
        await db.execute(
            select(CtemCaseIssue).where(
                CtemCaseIssue.case_id == case_id,
                CtemCaseIssue.source == close_reasons.SIGNAL_SOURCE,
                CtemCaseIssue.external_id == external_id,
            )
        )
    ).scalar_one_or_none()


async def member_of(db: AsyncSession, signal: CtemSignal) -> CtemCaseIssue | None:
    """The issue row that stands for *signal* on its case: its own, else the one it folded into (#6580).

    A signal release 1.261228.1 folded names no member: it is found by its CVE identity.
    """
    case_id = signal.case_id
    if case_id is None:
        return None
    row = await _row_of(db, case_id, str(signal.id))
    if row is not None:
        return row
    ref = (
        str((signal.decision or {}).get(advisory_members.FOLDED_INTO) or "")
        if isinstance(signal.decision, dict)
        else ""
    )
    if ref.startswith(f"{close_reasons.SIGNAL_SOURCE}:"):
        row = await _row_of(db, case_id, ref.partition(":")[2])
        if row is not None:
            return row
    identity = advisory_members.member_identity(signal)
    if identity is None:
        return None
    found = await db.execute(
        select(CtemCaseIssue, CtemSignal)
        .join(CtemSignal, advisory_members.member_join(case_id, open_only=False))
        .where(func.lower(CtemSignal.source_provider) == identity[0])
        .order_by(CtemSignal.first_seen_at, CtemSignal.id)
        .limit(advisory_members.MEMBER_SCAN_LIMIT)
    )
    rows = [
        (issue, other)
        for issue, other in found.all()
        if advisory_members.identities_match(advisory_members.member_identity(other), identity)
    ]
    if not rows:
        return None
    devices = await advisory_members.devices_of(
        db, signal.organization_id, [signal, *(other for _issue, other in rows)]
    )
    own = advisory_members.member_identity(signal, devices)
    return next((issue for issue, other in rows if advisory_members.member_identity(other, devices) == own), None)


async def open_at_source(db: AsyncSession, member: CtemCaseIssue) -> int:
    """How many signals standing behind *member* (its own and those folded into it) their source has not closed (#6580).

    A signal closed before the mark existed carries none: its exposure finding, fixed at source, answers for it.
    """
    rows = list(
        (
            await db.execute(
                select(CtemSignal)
                .outerjoin(CtemCaseIssue, advisory_members.member_join(member.case_id, open_only=False))
                .where(
                    CtemSignal.case_id == member.case_id,
                    (CtemCaseIssue.id.is_(None)) | (cast(CtemSignal.id, String) == member.external_id),
                )
            )
        ).scalars()
    )
    own = next((row for row in rows if str(row.id) == member.external_id), None)
    names = advisory_members.member_identity(own) if own is not None else None
    alike = [row for row in rows if advisory_members.identities_match(advisory_members.member_identity(row), names)]
    devices = await advisory_members.devices_of(db, own.organization_id, alike) if own is not None and alike else {}
    identity = advisory_members.member_identity(own, devices) if own is not None else None
    ref = f"{close_reasons.SIGNAL_SOURCE}:{member.external_id}"
    count = 0
    unrecorded: list[CtemSignal] = []
    for row in rows:
        decision = row.decision if isinstance(row.decision, dict) else {}
        same = (
            row is own
            or decision.get(advisory_members.FOLDED_INTO) == ref
            or (identity and advisory_members.member_identity(row, devices) == identity)
        )
        if not same or decision.get(CLOSED_AT_SOURCE):
            continue
        count += 1
        if CLOSED_AT_SOURCE not in decision:
            unrecorded.append(row)
    return count - await _ended_findings(db, unrecorded) if unrecorded else count


async def _ended_findings(db: AsyncSession, signals: list[CtemSignal]) -> int:
    """How many of *signals* (one organization) have an exposure finding at source, none of them open."""
    from app.models.exposure_finding import ExposureFinding
    from app.services.exposure_findings import of_signals

    pairs = [((s.source_provider or "").lower(), s.source_external_id or "") for s in signals]
    wanted = [pair for pair in pairs if all(pair)]
    if not wanted:
        return 0
    found = await db.execute(
        select(
            func.lower(ExposureFinding.source_provider),
            ExposureFinding.external_id,
            ExposureFinding.state,
            ExposureFinding.other_issues,
        ).where(ExposureFinding.organization_id == signals[0].organization_id, *of_signals(wanted))
    )
    states: dict[tuple[str, str], set[str]] = {}
    for provider, external_id, state, others in found.all():
        for issue_id in (external_id, *(others or ())):
            states.setdefault((str(provider), str(issue_id)), set()).add(str(state))
    return sum(pair in states and "open" not in states[pair] for pair in pairs)


__all__ = [
    "CLOSED_AT_SOURCE",
    "mark_source_state",
    "member_of",
    "open_at_source",
]
