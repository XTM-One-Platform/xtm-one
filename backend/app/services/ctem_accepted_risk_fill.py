# SPDX-License-Identifier: Apache-2.0

"""#6744: the risks accepted before the ledger, written into it once.

- :func:`fill_cases`: one entry per accepted case that has none, with what the case held when it was accepted. This is
  the only reader of an acceptance from the case history: a member, a key or a CVE whose event is after the acceptance
  was not accepted, and a signal that left the case, or whose devices a sighting changed, is read as recorded then
  (``covered_devices``, #6703). A case that has an entry is never read again, so a second run changes nothing.
- :func:`fill_policy`: the list an instance not yet updated saved in the exposure policy after the migration moved it.

What the history does not say (who accepted, whose words the reason is) stays unknown and is counted. What it cannot
establish (:data:`MERGED_LATER`, :data:`DEVICE_COUNT`) is not covered and is listed on the entry for a person. Nothing
is opened, reopened, asked or sent back to the gate. The caller commits.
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
    REASON_NONE,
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
    from app.services.ctem_gate_answer import accepted_evidence, says_no_reason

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
    elif says_no_reason(case.accepted_reason):
        source = REASON_NONE
    return ledger.Acceptance(by=by, at=move.at, via=via, item=item, reason_source=source)


#: What :func:`fill_case` could not establish (``CtemAcceptedRisk.to_confirm``): what came with a case merged after the
#: acceptance, a device count of the title the entry does not reach, and a history that could not be read.
MERGED_LATER, DEVICE_COUNT, UNREAD = "merged_later", "device_count", "unread"
#: The names one doubt lists at most.
NAMED_MAX = 50


def own_keys(keys: Sequence[str], taken: set[str]) -> list[str]:
    """The *keys* a case had before it *took* others by a later merge or retarget (pure).

    They are appended to its own, so the first is always its own; a key it shares with a merged case is not told
    apart and is left out.
    """
    return [key for index, key in enumerate(keys) if index == 0 or key not in taken]


async def fill_case(db: AsyncSession, case: Any, *, now: datetime) -> CtemAcceptedRisk:
    """The entry of an accepted *case* that has none, read from its history: what it establishes, never more."""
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
    merged = {
        key for row in events if row.kind == "merge" and later(row) for key in (row.to_value or "").split(", ") if key
    }
    taken = merged | {
        key
        for row in events
        if row.kind == "retargeted" and later(row)
        for key in (row.to_value or "").split(", ")
        if key
    }
    keys = own_keys([key for key in case.keys or [] if isinstance(key, str)], taken)
    own_cves = {cve.upper() for key in keys if key not in taken and (cve := loop.cve_of_key(key))}

    def came_with_merge(signal: Any) -> bool:
        """A merged case brings its events with their own dates: only what the case's own keys name is its own."""
        cves, fix = set(loop.signal_cves(signal)), loop.device_fix_of(signal)
        named = {loop.fix_of(signal).key, *((fix.key,) if fix else ())}
        return bool(merged) and not (cves and cves <= own_cves) and not named & (set(keys) - taken)

    recorded = await recorded_members(db, case)
    members: list[tuple[Any, str]] = []
    doubtful: list[str] = []
    for signal in signals:
        issue, ref = ledger.source_issue_of(signal), f"signal:{signal.id}"
        if first.get(issue if issue in refs else ref, False):
            continue
        if came_with_merge(signal):
            doubtful.append(str(signal.subject_label or signal.subject_ref))
            continue
        members.append((recorded.pop(ref, None) or member_of(signal), issue))
    members += [(member, "") for member in recorded.values()]
    issues = [ref for ref in refs if not ref.startswith(f"{loop.SIGNAL_SOURCE}:") and not first.get(ref, False)]
    if merged:
        # Neither an issue nor a recorded CVE says which case held it: only those a kept signal carries are known.
        known = {issue for _, issue in members}
        doubtful += [ref for ref in issues if ref not in known]
        issues = [ref for ref in issues if ref in known]
    entry = await ledger.write_for_case(
        db,
        case,
        actor=rules.SYSTEM_ACTOR,
        at=now,
        members=members,
        issues=issues,
        cves=[] if merged else loop.recorded_cves([row for row in events if not later(row)])["cve_ids"],
        keys=keys,
        fix_keys=set() if merged else {fix.key for s in signals if (fix := loop.device_fix_of(s))},
        accepted=await _acceptance(db, case, events),
    )
    entry.created_at = since
    entry.to_confirm = _doubts(case, entry, list(dict.fromkeys(doubtful)))
    return entry


def _doubts(case: Any, entry: CtemAcceptedRisk, doubtful: Sequence[str]) -> list[dict[str, Any]]:
    from app.services.ctem_case_title_count import claimed_devices

    out: list[dict[str, Any]] = []
    if doubtful:
        out.append({"code": MERGED_LATER, "names": list(doubtful[:NAMED_MAX]), "count": len(doubtful)})
    said = claimed_devices(str(case.title or ""))
    held = len({ledger.fold(name) for raw in entry.covers for name in raw.get("names") or []})
    if said and said != held:
        out.append({"code": DEVICE_COUNT, "said": said, "held": held})
    return out


async def _keys_alone(db: AsyncSession, case: Any, *, now: datetime) -> CtemAcceptedRisk:
    """The entry of a *case* whose history cannot be read: the first key it holds, the rest to be confirmed."""
    from app.services import ctem_cases as rules

    entry = await ledger.write_for_case(
        db,
        case,
        actor=rules.SYSTEM_ACTOR,
        at=now,
        members=[],
        issues=[],
        cves=[],
        keys=[key for key in case.keys or [] if isinstance(key, str)][:1],
        accepted=ledger.Acceptance(),
    )
    entry.created_at = rules.as_utc(case.state_since) or now
    entry.to_confirm = [{"code": UNREAD}]
    return entry


async def fill_cases(db: AsyncSession, *, now: datetime | None = None, limit: int = BATCH) -> dict[str, int]:
    """Write the entry of the accepted cases that have none; ``{written, to_confirm, no_person, no_reason_source}``.

    Every case gets one, so none keeps the signals waiting (:func:`app.services.ctem_accepted_risks.unfilled`).
    """
    from app.models.ctem_case import CtemCase

    now = now or datetime.now(UTC)
    query = (
        select(CtemCase)
        .where(ledger.unfilled())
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
            logger.warning("CTEM accepted risk of case %s: its history cannot be read", case_id, exc_info=True)
            await db.refresh(case)
            entry = await _keys_alone(db, case, now=now)
        counts["written"] += 1
        counts["to_confirm"] += int(bool(entry.to_confirm))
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
                until: datetime | None = datetime.combine(
                    date.fromisoformat(str(line["expires_on"])), time(23, 59, 59), tzinfo=UTC
                )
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
                "CTEM: %d accepted risk(s) of the exposure policy of %s cannot be read",
                len(unread),
                row.organization_id,
            )
            policy["accepted_risks"] = unread
        if unread != lines or not lines:
            row.settings = {**row.settings, "prioritization_policy": policy}
    return written
