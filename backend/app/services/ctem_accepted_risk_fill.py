# SPDX-License-Identifier: Apache-2.0

"""#6744: the risks accepted before the ledger, written into it once.

- :func:`fill_cases`: one entry per accepted case that has none, with what the case held when it was accepted. This is
  the only reader of an acceptance from the case history: a member, a key or a CVE whose event is after the acceptance
  was not accepted, and a signal that left the case, or whose devices a sighting changed, is read as recorded then
  (``covered_devices``, #6703). A case that has an entry is never read again, so a second run changes nothing.
- :func:`fill_policy`: the list an instance not yet updated saved in the exposure policy after the migration moved it.
- :func:`repair_entries`: the entries written before #6885, whose figures or devices the fill got wrong, once each.
- :func:`correct_reason_sources`: whose words the reason is, on the entries written before #6840.

What the history does not say (who accepted, whose words the reason is) stays unknown and is counted. What it cannot
establish (:data:`MERGED_LATER`, :data:`DEVICE_COUNT`) is not covered and is listed on the entry for a person. Nothing
is opened, reopened, asked or sent back to the gate. The caller commits.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any

from sqlalchemy import or_, select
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
from app.services import ctem_accepted_risk_facts as figures
from app.services import ctem_accepted_risks as ledger

logger = logging.getLogger(__name__)

#: The accepted cases one run writes at most.
BATCH = 50


def option_accepts(option: str, label: str = "") -> bool:
    """Whether the option a person chose says it accepts the risk (pure).

    Until #6752 the accept-risk card recorded nearly any option as an accept, a close included. Here an option that
    does not say it is left for a person to confirm.
    """
    from app.services.ctem_gate_answer import text_accepts_risk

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
    from app.services.ctem_cases_store import ACCEPTED_REASON_KIND
    from app.services.ctem_gate_answer import accepted_evidence, says_no_reason

    corrected = _card_reason(case, events)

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
        option, label = _chosen(answer, events, move.at)
        if option and not option_accepts(option, label):
            return ledger.Acceptance(item=item), {
                "code": NOT_ACCEPTED,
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


def _card_reason(case: Any, events: Sequence[Any]) -> bool:
    """Whether the reason of *case* is the text its card proposed, put back by the platform after the acceptance (pure).

    The platform's note says so (``ctem_gate_answer.REASON_CORRECTED_NOTE``), and no person edited the reason since.
    """
    from app.services.ctem_cases_store import ACCEPTED_REASON_KIND
    from app.services.ctem_gate_answer import corrected_reason

    moves = [e.at for e in events if e.kind == "state" and e.to_value == "accepted_risk"]
    notes = [e for e in events if e.kind == "note" and corrected_reason(e.reason) and moves and e.at >= max(moves)]
    if not notes:
        return False
    note = max(notes, key=lambda e: e.at)
    if any(e.kind == ACCEPTED_REASON_KIND and e.at >= note.at for e in events):
        return False
    return str(case.accepted_reason or "").startswith(corrected_reason(note.reason))


async def correct_reason_sources(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Say on the entries written before #6840 that their reason is the card's; how many changed.

    Only whose words the reason is changes: nothing the entry holds is read again. An entry whose reason was edited
    since, or is not the text of its case, is left as it is. The entries read are those of a corrected case alone.
    """
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_cases_store import ACCEPTED_REASON_KIND
    from app.services.ctem_gate_answer import CORRECTED_HEAD

    risk, event = CtemAcceptedRisk, CtemCaseEvent
    noted = select(event.id).where(
        event.case_id == risk.case_id, event.kind == "note", event.reason.startswith(CORRECTED_HEAD, autoescape=True)
    )
    query = (
        select(risk, CtemCase)
        .join(CtemCase, CtemCase.id == risk.case_id)
        .where(
            risk.ended_at.is_(None),
            CtemCase.state == "accepted_risk",
            or_(risk.reason_source.is_(None), risk.reason_source == REASON_PERSON),
            noted.exists(),
        )
        .with_for_update(of=risk, skip_locked=True)
    )
    changed = 0
    for entry, case in (await db.execute(query)).tuples().all():
        edited = any(
            line.get("change") == "edited" and {"reason", "reason_source"} & set(line.get("after") or {})
            for line in entry.history or []
        )
        if edited or entry.reason != str(case.accepted_reason or "")[:2000]:
            continue
        said = event.kind.in_(("state", "note", ACCEPTED_REASON_KIND))
        events = list((await db.execute(select(event).where(event.case_id == case.id, said))).scalars())
        if _card_reason(case, events):
            changed += ledger.amend(
                db, entry, actor=SYSTEM_ACTOR, at=now or datetime.now(UTC), reason_source=REASON_CARD
            )
    return changed


def _chosen(answer: Any, events: Sequence[Any], at: datetime) -> tuple[str, str]:
    """The key and label of the option chosen, from the decision, else from the last gate answered by then (pure)."""
    if isinstance(answer, dict):
        return str(answer.get("option") or "").strip(), str(answer.get("label") or "").strip()
    answered = [e for e in events if e.kind == "gate" and e.to_value == "answered" and e.at <= at]
    return (str(answered[-1].evidence or "").strip() if answered else ""), ""


#: What :func:`fill_case` could not establish (``CtemAcceptedRisk.to_confirm``): what came with a case merged after the
#: acceptance, a device count of the title the entry does not reach, a history that could not be read, and an answer
#: that chose something else than to accept.
MERGED_LATER, DEVICE_COUNT, UNREAD, NOT_ACCEPTED = "merged_later", "device_count", "unread", "not_accepted"
#: The names one doubt lists at most.
NAMED_MAX = 50


def own_keys(keys: Sequence[str], taken: set[str]) -> list[str]:
    """The *keys* a case had before it *took* others by a later merge or retarget (pure).

    They are appended to its own, so the first is always its own; a key it shares with a merged case is not told
    apart and is left out.
    """
    return [key for index, key in enumerate(keys) if index == 0 or key not in taken]


@dataclass
class _Held:
    """What the history of a case says it held when its risk was accepted."""

    events: list[Any]
    keys: list[str]
    #: The cases merged in since brought keys: what they brought is told apart.
    merged: bool
    members: list[tuple[Any, str]] = field(default_factory=list)
    #: Those of *members* a merge had put in doubt and the dates prove the case held.
    proven: list[tuple[Any, str]] = field(default_factory=list)
    said: list[figures.Said] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    doubtful: list[str] = field(default_factory=list)
    fix_keys: set[str] = field(default_factory=set)


def merged_all_newer(events: Sequence[Any], since: datetime) -> bool:
    """Whether every case merged after *since* was itself created after it (pure).

    A merge moves the events of a case with their own dates, and none says which case it was of. Each case has one
    ``created`` event: as many of them after *since* as merges, and none before but those of the case and of the cases
    merged before. A case with no such event, or one older than *since*, leaves the answer no.
    """
    from app.services import ctem_cases as rules

    def count(kind: str, later: bool) -> int:
        return sum(1 for e in events if e.kind == kind and ((rules.as_utc(e.at) or since) > since) is later)

    merges = count("merge", True)
    return bool(merges) and count("created", True) >= merges and count("created", False) <= 1 + count("merge", False)


async def _held_at(db: AsyncSession, case: Any, since: datetime) -> _Held:
    """What *case* held at *since*, when its risk was accepted."""
    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.ctem.signals.case_link import SIGNAL_HELD, SIGNAL_SOURCE
    from app.services.ctem_accepted_risk_edit import within
    from app.services.ctem_decision_devices import member_of, recorded_members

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
    keys = own_keys([key for key in case.keys or [] if isinstance(key, str)], taken)
    own_cves = {cve.upper() for key in keys if key not in taken and (cve := loop.cve_of_key(key))}

    def came_with_merge(signal: Any) -> bool:
        """A merged case brings its events with their own dates: only what the case's own keys name is its own."""
        cves, fix = set(loop.signal_cves(signal)), loop.device_fix_of(signal)
        named = {loop.fix_of(signal).key, *((fix.key,) if fix else ())}
        return bool(merged) and not (cves and cves <= own_cves) and not named & (set(keys) - taken)

    recorded = await recorded_members(db, case)
    all_newer = merged_all_newer(events, since)
    held = _Held(events, keys, bool(merged))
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
            before = joined_later is False and (rules.as_utc(signal.created_at) or since) <= since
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
        held.fix_keys = {fix.key for s in signals if (fix := loop.device_fix_of(s))}
    held.issues = issues
    return held


async def fill_case(db: AsyncSession, case: Any, *, now: datetime) -> CtemAcceptedRisk:
    """The entry of an accepted *case* that has none, read from its history: what it establishes, never more."""
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    since = rules.as_utc(case.state_since) or now
    held = await _held_at(db, case, since)
    known = [e for e in held.events if (rules.as_utc(e.at) or since) <= since]
    facts, doubt = figures.baseline(held.said)
    accepted, refused = await _acceptance(db, case, held.events)
    entry = await ledger.write_for_case(
        db,
        case,
        actor=SYSTEM_ACTOR,
        at=now,
        members=held.members,
        issues=held.issues,
        cves=[] if held.merged else loop.recorded_cves(known)["cve_ids"],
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
    from app.services.ctem_case_title_count import claimed_devices

    doubtful = list(dict.fromkeys(names))
    out: list[dict[str, Any]] = []
    if doubtful:
        out.append({"code": MERGED_LATER, "names": doubtful[:NAMED_MAX], "count": len(doubtful)})
    said = claimed_devices(str(case.title or ""))
    held = len({ledger.fold(name) for raw in covers for name in raw.get("names") or []})
    if said and said != held:
        out.append({"code": DEVICE_COUNT, "said": said, "held": held})
    return out


async def _keys_alone(db: AsyncSession, case: Any, *, now: datetime) -> CtemAcceptedRisk:
    """The entry of a *case* whose history cannot be read: the first key it holds, the rest to be confirmed."""
    from app.services import ctem_cases as rules
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    entry = await ledger.write_for_case(
        db,
        case,
        actor=SYSTEM_ACTOR,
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


def _written(entry: CtemAcceptedRisk) -> tuple[list[dict[str, Any]], bool]:
    """What *entry* covered when it was written, and whether that was changed since, by anyone (pure)."""
    for line in entry.history or []:
        if line.get("change") == "edited" and "covers" in (line.get("after") or {}):
            return list((line.get("before") or {}).get("covers") or []), True
    return list(entry.covers or []), False


def _by_the_fill(entry: CtemAcceptedRisk) -> bool:
    """Whether the fill wrote *entry*, dated from the acceptance, and not the acceptance itself (pure)."""
    created = (entry.history or [{}])[0].get("at")
    return bool(created) and datetime.fromisoformat(str(created)) > entry.created_at


def _read_a_member(entry: CtemAcceptedRisk, covers: Sequence[dict[str, Any]]) -> bool:
    """Whether a signal gave *entry* its figures: it left its subject in *covers*, beside the devices of the keys (pure)."""
    from app.services import ctem_case_loop as loop

    keys = [str(key) for key in entry.keys or []]
    of_key = {("asset", k[len(loop.DEVICE_KEY_PREFIX) :]) for k in keys if k.startswith(loop.DEVICE_KEY_PREFIX)}
    return any(tuple(subject) not in of_key for raw in covers for subject in raw.get("subjects") or [])


def _figures_of(entry: CtemAcceptedRisk, held: _Held, recorded: bool) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The figures of *entry* repaired, with their doubt: those a signal gave (*recorded*) are kept (pure).

    A kept score takes the sources that gave it when they are still read.
    """
    if not recorded:
        return figures.baseline(held.said)
    kept = {name: value for name, value in (entry.facts or {}).items() if name in figures.FIGURES}
    names = figures.missing(kept)
    read, doubt = figures.baseline(held.said, names)
    sources = {}
    for name, by in read[figures.SOURCES].items():
        known = {source: value for source, value in by.items() if name not in names and value <= kept[name]}
        if known and max(known.values()) == kept[name]:
            sources[name] = known
    return figures.completed({**kept, figures.SOURCES: sources}, read, names), doubt


async def _repair(db: AsyncSession, entry: CtemAcceptedRisk, case: Any, held: _Held, *, now: datetime) -> bool:
    """Repair *entry* from what its *case* *held* when the risk was accepted; whether what it says changed."""
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_accepted_risk_edit import within

    written, edited = _written(entry)
    facts, doubt = _figures_of(entry, held, _read_a_member(entry, written))
    covers, to_confirm, why = list(entry.covers or []), list(entry.to_confirm or []), []
    if not edited and _by_the_fill(entry):
        # Only devices the case is proven to have held then, added to what the entry covers: nothing else is accepted.
        items = [ledger.item_of(raw) for raw in covers]
        back = [item for item in ledger.group_items(held.proven) if not within(item, items)]
        if back:
            covers += [ledger.stored_item(item) for item in back]
            to_confirm = [d for d in to_confirm if d.get("code") not in (MERGED_LATER, DEVICE_COUNT)]
            to_confirm += _doubts(case, covers, held.doubtful)
            names = sorted({name for item in back for name in item.devices.names})[:NAMED_MAX]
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


async def repair_entries(db: AsyncSession, *, now: datetime | None = None, limit: int = BATCH) -> int:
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
            held = _Held([], [], merged=False)
        changed += await _repair(db, entry, case, held, now=now)
    if changed:
        await db.flush()
    return changed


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
