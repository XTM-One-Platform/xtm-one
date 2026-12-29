# SPDX-License-Identifier: Apache-2.0

"""Which risk acceptance covers a case."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets.settled_devices import named_devices
from app.services.ctem.risks import accepted_risks as ctem_accepted_risks


async def covering(
    db: AsyncSession,
    signal: Any,
    *,
    vertical: str,
    now: datetime,
    reach: tuple[frozenset[str], ...] | None = None,
    entries: Sequence[ctem_accepted_risks.Entry] | None = None,
) -> ctem_accepted_risks.Reading:
    """Which entries in force cover everything *signal* names; writes nothing.

    *signal* is read with its gate decision. *reach* (:func:`reach_of`) is what the gate resolved, with the asset
    groups; without it the names its decision holds are used. *entries*: ask these instead of those in force, to
    tell what a change would do.
    """
    from app.services.ctem.risks import case_keys
    from app.services.ctem.risks.decision_subject import subject_of
    from app.services.ctem.scoping import fix_resolution
    from app.services.ctem.scoping.decision_devices import compares_devices

    if entries is None:
        entries = await ctem_accepted_risks.entries_in_force(db, signal.organization_id, vertical, now=now)
    if not entries:
        return ctem_accepted_risks.Reading()
    fix = fix_resolution.fix_of(signal)
    fix_keys = {fix.key, case_keys.canonical_key(fix.key), *(fix.aliases or ())} - {""}
    subject = subject_of(signal.subject_kind, signal.subject_ref)
    record = ctem_accepted_risks._record(signal)
    if reach is None:
        named = [*(record.get(k) or [] for k in ("assets", "asset_groups", "unmatched_assets"))]
        reach = tuple(frozenset({ctem_accepted_risks.fold(name)}) for names in named for name in names)
    entries = tuple(entry for entry in entries if ctem_accepted_risks.weighs(entry, signal))
    rows = [(entry, item) for entry in entries for item in entry.items]
    comparing = ctem_accepted_risks._Comparison(
        db, signal, named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision), reach
    )

    def naming(name: Any) -> list[tuple[ctem_accepted_risks.Entry, ctem_accepted_risks.Item]]:
        wanted = (ctem_accepted_risks.NAMED, ctem_accepted_risks.fold(name))
        return [(e, i) for e, i in rows if wanted in {(kind, ctem_accepted_risks.fold(ref)) for kind, ref in i.subjects}]

    # What an entry names in words covers every flaw of it: the subject itself, or each product the signal is about.
    asked = [[naming(signal.subject_ref)], [naming(p) for p in record.get("products") or []]]
    cves = case_keys.signal_cves(signal)
    fixes = {fix.key} | ({named_fix.key} if (named_fix := fix_resolution.device_fix_of(signal)) else set())
    fixes = {key for key in fixes if key.startswith(fix_resolution.FIX_KEY_PREFIX)}
    if not compares_devices(signal, fix.key):
        # A threat, a blind spot: the subject is what the person decided on, for this fix.
        about = [(e, i) for e, i in rows if subject[1] and subject in i.subjects and fix_keys & e.keys]
        if about:
            return ctem_accepted_risks.Reading(held=(about[0][0],))
    elif cves:
        asked.append([[(e, i) for e, i in rows if cve in i.cves] for cve in cves])
    else:
        asked.append([[(e, i) for e, i in rows if subject in i.subjects or fixes & e.keys]])
    try:
        for groups in asked:
            if not groups or not all(groups):
                continue
            held: dict[uuid.UUID, ctem_accepted_risks.Entry] = {}
            for group in groups:
                by = await comparing.holding(group)
                if not by:
                    break
                held.update({entry.id: entry for entry in by})
            else:
                return ctem_accepted_risks.Reading(held=tuple(held.values()), compared=comparing.compared)
    except ctem_accepted_risks._InventoryUnreadError:
        return ctem_accepted_risks.Reading(held=(rows[0][0],), compared=True, unread=True)
    return ctem_accepted_risks.Reading(new_device=any(groups and all(groups) for groups in asked))


async def accept_case(db: AsyncSession, case: Any, *, actor: str, at: datetime, accepted: ctem_accepted_risks.Acceptance) -> None:
    """The entry of *case*, just accepted as a risk by a person, with the flaws and devices it holds now.

    An entry still open on it, from an acceptance that ended without this module, is ended first.
    """
    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.risks.decision_subject import member_of
    from app.services.ctem.scoping import case_relevance, fix_resolution
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    if getattr(case, "demo", False):
        return
    earlier = await ctem_accepted_risks.entry_of_case(db, case.id)
    if earlier is not None:
        if ctem_accepted_risks.status_of(earlier, at) == "expired":
            ctem_accepted_risks.expire(db, earlier)
        else:
            ctem_accepted_risks.end(db, earlier, actor=actor, at=at, reason="the case was accepted again")
        await db.flush()
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    held = await db.execute(
        select(CtemCaseIssue.source, CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case.id)
    )
    recorded = await db.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == case_relevance.CVE_RECORD_KIND)
    )
    await ctem_accepted_risks.write_for_case(
        db,
        case,
        actor=actor,
        at=at,
        members=[(member_of(s), ctem_accepted_risks.source_issue_of(s)) for s in signals],
        issues=[f"{source}:{ref}" for source, ref in held.all() if source != SIGNAL_SOURCE],
        cves=case_relevance.recorded_cves(list(recorded.scalars()))["cve_ids"],
        keys=case.keys or [],
        fix_keys={fix.key for s in signals if (fix := fix_resolution.device_fix_of(s))},
        accepted=accepted,
    )


async def takes(db: AsyncSession, case: Any, signal: Any, *, now: datetime) -> bool:
    """Whether the accepted *case* may hold *signal*: the entry of the case alone covers everything it names.

    Devices an unreadable inventory leaves uncompared are not covered: the gate waits for them.
    """
    entries = await ctem_accepted_risks.entries_in_force(db, case.organization_id, case.vertical, now=now)
    own = [entry for entry in entries if entry.case_id == case.id]
    if not own:
        return True  # Not in the ledger yet, or past its date: decided there, not here.
    issue = ctem_accepted_risks.source_issue_of(signal)
    if issue and any(issue in item.issues for entry in own for item in entry.items):
        return True
    reading = await covering(db, signal, vertical=case.vertical, now=now, entries=own)
    return bool(reading.held) and not reading.unread
