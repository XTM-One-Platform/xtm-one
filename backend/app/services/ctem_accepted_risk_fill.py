# SPDX-License-Identifier: Apache-2.0

"""#6744: the risks accepted before the ledger, written into it once.

- :func:`fill_cases`: one entry per accepted case that has none, with what the case held when it was accepted. This is
  the only reader of an acceptance from the case history: a member, a key or a CVE whose event is after the acceptance
  was not accepted, and a signal that left the case, or whose devices a sighting changed, is read as recorded then
  (``covered_devices``, #6703). A case that has an entry is never read again, so a second run changes nothing.
- :func:`fill_policy`: the list an instance not yet updated saved in the exposure policy after the migration moved it.

What the history does not say (who accepted, whose words the reason is) stays unknown and is counted. The caller
commits.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import (
    ORIGIN_DIRECT,
    REASON_CARD,
    REASON_PERSON,
    VIA_AGENT,
    VIA_CARD,
    VIA_POLICY,
    CtemAcceptedRisk,
)
from app.services import ctem_accepted_risks as ledger

logger = logging.getLogger(__name__)

#: The accepted cases one run writes at most.
BATCH = 50


async def _acceptance(db: AsyncSession, case: Any, events: Sequence[Any]) -> ledger.Acceptance:
    """Who accepted *case*, when and how, as its history says; what it does not say is ``None``."""
    from app.models.work_item import WorkItem
    from app.services.ctem_cases_store import ACCEPTED_REASON_KIND
    from app.services.ctem_gate_answer import accepted_evidence

    moves = [e for e in events if e.kind == "state" and e.to_value == "accepted_risk"]
    if not moves:
        return ledger.Acceptance()
    move = moves[-1]
    by = ledger.person_id(move.actor)
    applied = accepted_evidence(move.evidence)
    edited = [e for e in events if e.kind == ACCEPTED_REASON_KIND and e.at >= move.at]
    via = item = source = None
    if applied is not None:
        platform, item = applied
        via = VIA_CARD if platform else VIA_AGENT
        payload = await db.scalar(select(WorkItem.payload).where(WorkItem.id == item))
        answer = (payload or {}).get("answer") if isinstance(payload, dict) else None
        if isinstance(answer, dict):
            source = REASON_PERSON if str(answer.get("text") or "").strip() else REASON_CARD
    elif by is not None:
        source = REASON_PERSON  # The case page asks for the person's words.
    if edited:
        source = REASON_PERSON
    return ledger.Acceptance(by=by, at=move.at, via=via, item=item, reason_source=source)


async def fill_case(db: AsyncSession, case: Any, *, now: datetime) -> CtemAcceptedRisk:
    """The entry of an accepted *case* that has none, read from its history."""
    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.ctem_decision_devices import member_of, recorded_members

    since = rules.as_utc(case.state_since) or now
    event = CtemCaseEvent
    query = select(event).where(event.case_id == case.id).order_by(event.at.asc(), event.id.asc())
    events = list((await db.execute(query)).scalars())
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    rows = await db.execute(
        select(CtemCaseIssue.source, CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case.id)
    )
    refs = {f"{source}:{ref}" for source, ref in rows.all()}

    def later(row: Any) -> bool:
        return (rules.as_utc(row.at) or since) > since

    first: dict[str, bool] = {}
    for row in events:
        if row.kind in ("issue_added", "signal") and row.issue and row.to_value not in rules.SIGNAL_HELD:
            first.setdefault(row.issue, later(row))
    recorded = await recorded_members(db, case)
    members: list[tuple[Any, str]] = []
    for signal in signals:
        issue, ref = ledger.source_issue_of(signal), f"signal:{signal.id}"
        if first.get(issue if issue in refs else ref, False):
            continue
        members.append((recorded.pop(ref, None) or member_of(signal), issue))
    members += [(member, "") for member in recorded.values()]
    taken = {
        key for row in events if row.kind in ("merge", "retargeted") and later(row)
        for key in (row.to_value or "").split(", ")
    }
    entry = await ledger.write_for_case(
        db,
        case,
        actor=rules.SYSTEM_ACTOR,
        at=now,
        members=members,
        issues=[ref for ref in refs if not ref.startswith(f"{loop.SIGNAL_SOURCE}:") and not first.get(ref, False)],
        cves=loop.recorded_cves([row for row in events if not later(row)])["cve_ids"],
        keys=[key for key in case.keys or [] if key not in taken],
        fix_keys={fix.key for s in signals if (fix := loop.device_fix_of(s))},
        accepted=await _acceptance(db, case, events),
    )
    entry.created_at = since
    return entry


async def fill_cases(db: AsyncSession, *, now: datetime | None = None, limit: int = BATCH) -> dict[str, int]:
    """Write the entry of the accepted cases that have none; ``{written, no_person, no_reason_source, failed}``."""
    from app.models.ctem_case import CtemCase

    now = now or datetime.now(UTC)
    risk = CtemAcceptedRisk
    known = select(risk.id).where(risk.case_id == CtemCase.id, risk.ended_at.is_(None)).exists()
    query = (
        select(CtemCase)
        .where(CtemCase.state == "accepted_risk", CtemCase.demo.is_(False), ~known)
        .order_by(CtemCase.state_since.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    counts: Counter[str] = Counter()
    for case in list((await db.execute(query)).scalars()):
        case_id = case.id
        try:
            async with db.begin_nested():
                entry = await fill_case(db, case, now=now)
        except Exception:
            # One case that cannot be read never keeps the others out of the ledger.
            logger.warning("CTEM accepted risk of case %s not written in the ledger", case_id, exc_info=True)
            counts["failed"] += 1
            continue
        counts["written"] += 1
        counts["no_person"] += int(entry.accepted_by_user_id is None)
        counts["no_reason_source"] += int(entry.reason_source is None)
    return {key: count for key, count in counts.items() if count}


async def fill_policy(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Move the accepted risks still stored in an exposure policy into the ledger; how many were written.

    A line whose subject and place an entry entered directly already has is not written again. A line with no subject
    or no readable date stays where it is, logged.
    """
    from app.models.domain_settings import ExposurePolicySettings

    now = now or datetime.now(UTC)
    settings = ExposurePolicySettings
    held = settings.settings["prioritization_policy"]["accepted_risks"]
    written = 0
    for row in (await db.execute(select(settings).where(held.is_not(None)).with_for_update())).scalars():
        policy = dict((row.settings or {}).get("prioritization_policy") or {})
        lines = policy.pop("accepted_risks", None)
        lines = lines if isinstance(lines, list) else []
        known = {
            (ledger.fold(e.title), ledger.place_of(e))
            for e in await ledger.rows_of(db, row.organization_id, "cyber")
            if e.origin == ORIGIN_DIRECT
        }
        unread = []
        for line in lines:
            subject = str(line.get("subject") or "").strip() if isinstance(line, dict) else ""
            scope = str(line.get("scope") or "").strip() if isinstance(line, dict) else ""
            try:
                until = datetime.combine(date.fromisoformat(str(line["expires_on"])), time(23, 59, 59), tzinfo=UTC)
            except (KeyError, TypeError, ValueError):
                until = None
            if not subject or until is None:
                unread.append(line)
                continue
            if (ledger.fold(subject), ledger.fold(scope)) in known:
                continue
            ledger.add_direct(
                db,
                organization_id=row.organization_id,
                vertical="cyber",
                title=subject,
                items=[ledger.named_item(subject, [scope] if scope else [])],
                facts=None,
                owner=(None, None, str(line.get("owner") or "")),
                reason=str(line.get("reason") or ""),
                expires_at=until,
                accepted=ledger.Acceptance(via=VIA_POLICY),
                actor="system",
                at=now,
            )
            written += 1
        if unread:
            logger.warning(
                "CTEM: %d accepted risk(s) of the exposure policy of %s cannot be read", len(unread), row.organization_id
            )
            policy["accepted_risks"] = unread
        if unread != lines or not lines:
            row.settings = {**row.settings, "prioritization_policy": policy}
    return written
