# SPDX-License-Identifier: Apache-2.0

"""Filling a risk acceptance with the cases it covers."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import REASON_CARD, REASON_NONE, REASON_PERSON, VIA_AGENT, VIA_CARD, CtemAcceptedRisk
from app.services.ctem.risks import accepted_risk_facts as figures
from app.services.ctem.risks import accepted_risk_fill as ctem_accepted_risk_fill
from app.services.ctem.risks import accepted_risks as ledger

logger = logging.getLogger(__name__)


def option_accepts(option: str, label: str = "") -> bool:
    """Whether the option a person chose says it accepts the risk (pure).

    Until #6752 the accept-risk card recorded nearly any option as an accept, a close included. Here an option that
    does not say it is left for a person to confirm.
    """
    from app.services.ctem.scoping.accept_answers import text_accepts_risk

    for value in (option, label):
        words = " ".join(value.replace("_", " ").replace("-", " ").casefold().split())
        if words.startswith(("accept", "approve", "set now")):
            return True
        if text_accepts_risk(words) and "without" not in words:
            return True
    return False


async def _acceptance(
    db: AsyncSession, case: Any, events: Sequence[Any]
) -> tuple[ledger.Acceptance, dict[str, Any] | None]:
    """Who accepted *case*, when and how, as its history says; what it does not say is ``None``.

    With the doubt (:data:`NOT_ACCEPTED`) when the person chose an option that is no accept: nobody accepted then.
    """
    from app.models.work_item import WorkItem
    from app.services.ctem.risks.close_reasons import ACCEPTED_REASON_KIND
    from app.services.ctem.scoping.accept_answers import accepted_evidence, says_no_reason

    corrected = ctem_accepted_risk_fill._card_reason(case, events)

    moves = [e for e in events if e.kind == "state" and e.to_value == "accepted_risk"]
    if not moves:
        return ledger.Acceptance(), None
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
        option, label = ctem_accepted_risk_fill._chosen(answer, events, move.at)
        if option and not option_accepts(option, label):
            return ledger.Acceptance(item=item), {
                "code": ctem_accepted_risk_fill.NOT_ACCEPTED,
                "option": label or option,
                "decision_item_id": str(item),
            }
        if isinstance(answer, dict):
            source = REASON_PERSON if str(answer.get("text") or "").strip() else REASON_CARD
    elif by is not None:
        source = REASON_PERSON  # The case page asks for the person's words.
    if corrected:
        source = REASON_CARD
    elif edited:
        source = REASON_PERSON
    elif says_no_reason(case.accepted_reason):
        source = REASON_NONE
    return ledger.Acceptance(by=by, at=move.at, via=via, item=item, reason_source=source), None


async def _held_at(db: AsyncSession, case: Any, since: datetime) -> ctem_accepted_risk_fill._Held:
    """What *case* held at *since*, when its risk was accepted."""
    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.core import clock
    from app.services.ctem.risks import case_keys
    from app.services.ctem.risks.accepted_risk_edit import within
    from app.services.ctem.risks.decision_subject import member_of
    from app.services.ctem.scoping import fix_resolution
    from app.services.ctem.scoping.decision_devices import recorded_members
    from app.services.ctem.signals.case_link import SIGNAL_HELD, SIGNAL_SOURCE

    event = CtemCaseEvent
    query = select(event).where(event.case_id == case.id).order_by(event.at.asc(), event.id.asc())
    events = list((await db.execute(query)).scalars())
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    rows = await db.execute(
        select(CtemCaseIssue.source, CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case.id)
    )
    refs = {f"{source}:{ref}" for source, ref in rows.all()}

    def later(row: Any) -> bool:
        return (clock.as_utc(row.at) or since) > since

    first: dict[str, bool] = {}
    for row in events:
        if row.kind in ("issue_added", "signal") and row.issue and row.to_value not in SIGNAL_HELD:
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
    keys = ctem_accepted_risk_fill.own_keys([key for key in case.keys or [] if isinstance(key, str)], taken)
    own_cves = {cve.upper() for key in keys if key not in taken and (cve := case_keys.cve_of_key(key))}

    def came_with_merge(signal: Any) -> bool:
        """A merged case brings its events with their own dates: only what the case's own keys name is its own."""
        cves, fix = set(case_keys.signal_cves(signal)), fix_resolution.device_fix_of(signal)
        named = {fix_resolution.fix_of(signal).key, *((fix.key,) if fix else ())}
        return bool(merged) and not (cves and cves <= own_cves) and not named & (set(keys) - taken)

    recorded = await recorded_members(db, case)
    all_newer = ctem_accepted_risk_fill.merged_all_newer(events, since)
    held = ctem_accepted_risk_fill._Held(events, keys, bool(merged))
    members, doubtful, late = held.members, held.doubtful, []
    for signal in signals:
        issue, ref = ledger.source_issue_of(signal), f"signal:{signal.id}"
        joined_later = first.get(issue if issue in refs else ref)
        if joined_later:
            late.append(signal)
            continue
        record = recorded.get(ref)
        member = record or member_of(signal), issue
        if came_with_merge(signal):
            # #6885: a merged case of the same key hides that the case held this one: only the dates tell them apart.
            before = joined_later is False and (clock.as_utc(signal.created_at) or since) <= since
            if not (all_newer and before):
                doubtful.append(str(signal.subject_label or signal.subject_ref))
                continue
            held.proven.append(member)
        recorded.pop(ref, None)
        members.append(member)
        held.said.append(figures.said_at(signal, record, since))
    members += [(member, "") for member in recorded.values()]
    held.said += [figures.Said(member.facts, member.facts) for member in recorded.values()]
    covered = ledger.group_items(members)
    for signal in late if merged else []:
        # What a later merge brought is named, not a duplicate of what the case held.
        [item] = ledger.group_items([(member_of(signal), "")])
        if not within(item, covered):
            doubtful += item.devices.names or (str(signal.subject_label or signal.subject_ref),)
    issues = [ref for ref in refs if not ref.startswith(f"{SIGNAL_SOURCE}:") and not first.get(ref, False)]
    if merged:
        # Neither an issue nor a recorded CVE says which case held it: only those a kept signal carries are known.
        known = {issue for _, issue in members}
        doubtful += [ref for ref in issues if ref not in known]
        issues = [ref for ref in issues if ref in known]
    else:
        held.fix_keys = {fix.key for s in signals if (fix := fix_resolution.device_fix_of(s))}
    held.issues = issues
    return held


async def fill_case(db: AsyncSession, case: Any, *, now: datetime) -> CtemAcceptedRisk:
    """The entry of an accepted *case* that has none, read from its history: what it establishes, never more."""
    from app.services.ctem.core import clock
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.scoping import case_relevance

    since = clock.as_utc(case.state_since) or now
    held = await _held_at(db, case, since)
    known = [e for e in held.events if (clock.as_utc(e.at) or since) <= since]
    facts, doubt = figures.baseline(held.said)
    accepted, refused = await _acceptance(db, case, held.events)
    entry = await ledger.write_for_case(
        db,
        case,
        actor=SYSTEM_ACTOR,
        at=now,
        members=held.members,
        issues=held.issues,
        cves=[] if held.merged else case_relevance.recorded_cves(known)["cve_ids"],
        keys=held.keys,
        fix_keys=held.fix_keys,
        accepted=accepted,
        facts=facts,
    )
    entry.created_at = since
    entry.to_confirm = figures.with_doubt(_doubts(case, entry.covers, held.doubtful), doubt)
    if refused is not None:
        # The case stays held as it is, so nothing opens; no word of the person is shown as an acceptance.
        entry.reason = ""
        entry.history = [{**line, "reason": ""} for line in entry.history]
        entry.to_confirm = [refused, *entry.to_confirm]
    return entry


def _doubts(case: Any, covers: Sequence[dict[str, Any]], names: Sequence[str]) -> list[dict[str, Any]]:
    from app.services.ctem.scoping.claimed_devices import claimed_devices

    doubtful = list(dict.fromkeys(names))
    out: list[dict[str, Any]] = []
    if doubtful:
        out.append({"code": ctem_accepted_risk_fill.MERGED_LATER, "names": doubtful[:ctem_accepted_risk_fill.NAMED_MAX], "count": len(doubtful)})
    said = claimed_devices(str(case.title or ""))
    held = len({ledger.fold(name) for raw in covers for name in raw.get("names") or []})
    if said and said != held:
        out.append({"code": ctem_accepted_risk_fill.DEVICE_COUNT, "said": said, "held": held})
    return out


async def fill_cases(db: AsyncSession, *, now: datetime | None = None, limit: int = ctem_accepted_risk_fill.BATCH) -> dict[str, int]:
    """Write the entry of the accepted cases that have none; ``{written, to_confirm, no_person, no_reason_source}``.

    Every case gets one, so none keeps the signals waiting (:func:`app.services.ctem.risks.accepted_risks.unfilled`).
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
            entry = await ctem_accepted_risk_fill._keys_alone(db, case, now=now)
        counts["written"] += 1
        counts["to_confirm"] += int(bool(entry.to_confirm))
        counts["no_person"] += int(entry.accepted_by_user_id is None)
        counts["no_reason_source"] += int(entry.reason_source is None)
    return {key: count for key, count in counts.items() if count}


async def _repair(db: AsyncSession, entry: CtemAcceptedRisk, case: Any, held: ctem_accepted_risk_fill._Held, *, now: datetime) -> bool:
    """Repair *entry* from what its *case* *held* when the risk was accepted; whether what it says changed."""
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks.accepted_risk_edit import within

    written, edited = ctem_accepted_risk_fill._written(entry)
    facts, doubt = ctem_accepted_risk_fill._figures_of(entry, held, ctem_accepted_risk_fill._read_a_member(entry, written))
    covers, to_confirm, why = list(entry.covers or []), list(entry.to_confirm or []), []
    if not edited and ctem_accepted_risk_fill._by_the_fill(entry):
        # Only devices the case is proven to have held then, added to what the entry covers: nothing else is accepted.
        items = [ledger.item_of(raw) for raw in covers]
        back = [item for item in ledger.group_items(held.proven) if not within(item, items)]
        if back:
            covers += [ledger.stored_item(item) for item in back]
            to_confirm = [d for d in to_confirm if d.get("code") not in (ctem_accepted_risk_fill.MERGED_LATER, ctem_accepted_risk_fill.DEVICE_COUNT)]
            to_confirm += _doubts(case, covers, held.doubtful)
            names = sorted({name for item in back for name in item.devices.names})[:ctem_accepted_risk_fill.NAMED_MAX]
            why.append(f"What the case held before the acceptance is covered: {', '.join(names) or 'no device named'}.")
    if [(entry.facts or {}).get(name) for name in figures.FIGURES] != [facts.get(name) for name in figures.FIGURES]:
        why.append("The scores and flags it was accepted with are corrected.")
    if doubt is not None:
        why.append(figures.doubt_text(doubt))
    if not why:
        entry.facts = facts
        return False
    recheck_at = entry.recheck_at
    to_confirm = figures.with_doubt(to_confirm, doubt)
    ledger.amend(
        db,
        entry,
        actor=SYSTEM_ACTOR,
        at=now,
        why=" ".join(why),
        covers=covers,
        to_confirm=to_confirm,
        facts=facts,
    )
    entry.recheck_at = recheck_at  # It covers no less: the signals it holds are not read again.
    return True


async def repair_entries(db: AsyncSession, *, now: datetime | None = None, limit: int = ctem_accepted_risk_fill.BATCH) -> int:
    """Repair the entries of accepted cases written before #6885, each once; how many changed.

    The figures are those known at the acceptance. The devices are repaired on an entry the fill wrote and nobody
    changed. No reason, date or owner moves, and no case or signal. An entry an instance not yet updated writes
    meanwhile is taken at the next run. When its history cannot be read, an entry keeps what a signal gave it.
    """
    from app.models.ctem_case import CtemCase

    now, risk = now or datetime.now(UTC), CtemAcceptedRisk
    query = (
        select(risk, CtemCase)
        .join(CtemCase, CtemCase.id == risk.case_id)
        .where(ledger.unrepaired())
        .order_by(risk.created_at, risk.id)
        .limit(limit)
        .with_for_update(of=risk, skip_locked=True)
    )
    changed = 0
    for entry, case in (await db.execute(query)).tuples().all():
        entry_id = entry.id
        try:
            async with db.begin_nested():
                held = await _held_at(db, case, entry.created_at)
        except Exception:
            logger.warning("CTEM accepted risk %s: the history of its case cannot be read", entry_id, exc_info=True)
            await db.refresh(entry)
            await db.refresh(case)
            held = ctem_accepted_risk_fill._Held([], [], merged=False)
        changed += await _repair(db, entry, case, held, now=now)
    if changed:
        await db.flush()
    return changed
