# SPDX-License-Identifier: Apache-2.0

"""Folding one open case into another."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import (
    case_due,
    case_merge,
    case_scoping_origin,
    case_severity,
    decision_due,
    gate_answers,
    merged_gates,
)
from app.services.ctem.core import clock
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import case_history, case_relevance, loop_requests, pending_events, stale_decisions
from app.services.ctem.scoping import open_cases as ctem_open_cases

logger = logging.getLogger(__name__)


def duplicate_groups(cases: list[Any]) -> list[list[Any]]:
    """The open cases that hold one fix, grouped, oldest first, groups of two or more only (#2558, pure).

    Two cases hold one fix when, once each key is spelled canonically (:func:`canonical_key`), they
    share their primary key (``keys[0]``), or share a key and the same ``remediation_kind``; sharing is
    transitive, so three cases joined two by two are one group. #6408: a key one case holds only as a
    secondary key (left by an earlier fold or join) never groups it with a case of another fix kind,
    so a per-cause coverage case is never folded into a control case that merely carries its cause key.
    """
    parent: dict[int, int] = {i: i for i in range(len(cases))}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: dict[tuple[str, str], int] = {}

    def join(index: int, slot: tuple[str, str]) -> None:
        if slot in owner:
            parent[root(index)] = root(owner[slot])
        else:
            owner[slot] = index

    for index, case in enumerate(cases):
        keys = list(case.keys or [])
        if keys:
            join(index, ("primary", case_keys.canonical_key(keys[0])))
        kind = str(getattr(case, "remediation_kind", None) or "")
        for key in keys:
            join(index, (f"kind:{kind}", case_keys.canonical_key(key)))
    groups: dict[int, list[Any]] = {}
    for index, case in enumerate(cases):
        groups.setdefault(root(index), []).append(case)

    def age(case: Any) -> tuple[datetime, str]:
        created = clock.as_utc(getattr(case, "created_at", None)) or datetime.max.replace(tzinfo=UTC)
        return created, str(case.id)

    return [sorted(g, key=age) for g in groups.values() if len(g) > 1]


def duplicate_refile_note(waiting: list[Any]) -> str:
    """The survivor's note when a merged duplicate was waiting for a decision (#6408): which cases, and why."""
    named = ", ".join(f"{c.id} ({(getattr(c, 'title', None) or '').strip()[:80]})" for c in waiting[:5])
    more = f" and {len(waiting) - 5} more" if len(waiting) > 5 else ""
    return (
        f"{len(waiting)} merged duplicate case(s) were waiting for a remediation decision: {named}{more} (#6408). "
        "Their open decision cards ended with the merge; one decision naming every member of this case is "
        "filed again. Answers already given are kept."
    )


#: The prefix of the remediation decision a fold supersedes on its survivor (#5572).
REMEDIATION_DECISION_PREFIX = "ctem:remediation:"


#: The result of a survivor's open remediation decision a device fold superseded (#5572).
SUPERSEDED_DECISION_RESULT = (
    "Cancelled by the platform: per-device case(s) were folded into this case (#5572); one decision naming "
    "every member device is filed again by the case loop."
)


#: The same when no case was folded: devices joined, reopened or left on the control read (#7550).
MOVED_DECISION_RESULT = (
    "Cancelled by the platform: the devices of this case changed ({moved}); one decision naming every member "
    "device is filed again by the case loop."
)


#: The ``loop_requested`` reason written on a survivor after a device fold (#5572).
FOLD_REFILE_REASON = "per-device case(s) folded in: one remediation decision naming every member device (#5572)"


#: The same when no case was folded (#7550).
MOVED_REFILE_REASON = "{moved}: one remediation decision naming every member device"


async def supersede_after_fold(
    db: AsyncSession,
    survivor: CtemCase,
    folded: int,
    events: pending_events.PendingEvents | None,
    now: datetime,
    counts: dict[str, int] | None = None,
    note: str | None = None,
    *,
    moved: str = "",
    only_open: bool = False,
) -> int:
    """After a device fold, supersede the survivor's open remediation decisions and ask the loop again (#5572).

    The survivor's open ``ctem:remediation:<id>`` cards were asked before the members joined: each is
    cancelled by the platform (never a person's cancel, ``work_item_case_decision_fold.platform_cancel``)
    and one ``loop_requested`` row asks the loop to file one decision naming every member device. A card
    a person answered is no longer open and is never touched; a card a run holds is left to it. A note on
    the survivor names what was folded (*note* replaces it). Answers how many cards were superseded; never raises.

    #7550: *moved* says which devices joined, reopened or left on the control read, apart from the *folded* cases.
    With *only_open* (devices only left) a case with no open remediation card writes and asks nothing: no card
    names a device that left, so nothing is to decide again.

    #7441: the gate of each card cancelled ends with it, so the decision filed next is recorded. A case that gate
    parked, left with no open decision, goes back to ``analyzing`` until then.
    """
    from app.services.work_item_case_decision_fold import platform_cancel

    superseded = 0
    ended: list[Any] = []
    fold_said = f"{folded} per-device case(s) folded into this case (#5572)" if folded or not moved else ""
    said = ", ".join(part for part in (fold_said, moved) if part)
    result = SUPERSEDED_DECISION_RESULT if fold_said else MOVED_DECISION_RESULT.format(moved=moved)
    reason = FOLD_REFILE_REASON if fold_said else MOVED_REFILE_REASON.format(moved=moved)
    try:
        async with db.begin_nested():
            cards = [
                item
                for item in await stale_decisions.open_decisions(db, str(survivor.id))
                if getattr(item, "correlation_key", None) == f"{REMEDIATION_DECISION_PREFIX}{survivor.id}"
            ]
            if only_open and not cards:
                return 0
            for item in cards:
                if getattr(item, "status", None) in ("claimed", "in_progress") and getattr(
                    item, "claimed_by_run_id", None
                ):
                    continue
                platform_cancel(item, result, now)
                ended.append(item)
                superseded += 1
            db.add(
                case_events.case_event(
                    survivor.id,
                    SYSTEM_ACTOR,
                    "note",
                    now,
                    reason=note
                    or (
                        f"{said}; {superseded} open remediation decision(s) superseded, one decision naming every member "
                        "device is filed again. Answers already given are kept."
                    ),
                )
            )
            history = (await case_history.events_of(db, [survivor.id])).get(survivor.id, [])
            for item in ended:
                merged_gates.end_card_waits(
                    db, survivor, item, history, now=now, evidence=gate_answers.DECISION_WITHDRAWN
                )
            if ended:
                await merged_gates.hand_back(db, survivor, history, now=now)
            asked = loop_requests.request_loop(
                db, events, survivor, actor=SYSTEM_ACTOR, reason=reason, history=history, now=now
            )
    except Exception:
        logger.warning("CTEM case %s: decisions not superseded after a fold", survivor.id, exc_info=True)
        return 0
    if counts is not None:
        counts["superseded"] = counts.get("superseded", 0) + superseded
        counts["requested"] = counts.get("requested", 0) + int(asked)
    return superseded


async def fold_keeping_urgency(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    survivor: CtemCase,
    others: list[CtemCase],
    reason: str,
    now: datetime,
) -> bool:
    """:func:`_fold_cases`, then, as for any join, the most urgent severity and the earliest SLA win (#5409).

    #6450: a folded case scoped ``proven not affected`` gives neither, as in ``merge_cases``.
    """
    settled = await case_scoping_origin.not_affected_cases(db, [c.id for c in others])
    joined = [survivor, *(c for c in others if c.id not in settled)]
    severities = [c.severity for c in joined if c.severity in case_severity.SEVERITY_RANK]
    slas = [due for c in joined if (due := clock.as_utc(c.sla_due_at)) is not None]
    if not await fold_cases(db, organization_id, vertical, survivor, others, reason, now):
        return False
    urgency = case_due.urgency_of(survivor)
    if severities:
        survivor.severity = min(severities, key=case_severity.severity_rank)
    if slas:
        case_due.move_sla(survivor, min(slas))
    if (moved := case_due.moved_event(survivor, urgency, now)) is not None:
        db.add(moved)
    await decision_due.follow_case(db, survivor, now=now)
    return True


async def fold_cases(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    survivor: CtemCase,
    others: list[CtemCase],
    reason: str,
    now: datetime,
) -> bool:
    """Merge *others* into *survivor* under every key's lock, in a savepoint; False when it failed (logged)."""
    try:
        async with db.begin_nested():
            for key in sorted({case_keys.canonical_key(k) for c in [survivor, *others] for k in c.keys or []}):
                await ctem_open_cases.hold_key_lock(db, organization_id, vertical, key)
            await case_merge.merge_cases(
                db,
                organization_id=organization_id,
                vertical=vertical,
                target_id=survivor.id,
                source_ids=[c.id for c in others],
                actor=SYSTEM_ACTOR,
                reason=reason,
                now=now,
            )
    except Exception:
        logger.warning("CTEM duplicate cases of %s not merged; the next sweep retries", survivor.id, exc_info=True)
        return False
    return True


def note_rekeyed_cves(
    db: AsyncSession, survivor: Any, cves: list[str], kev: frozenset[str] | set[str], now: datetime
) -> None:
    """Record on *survivor* the CVEs it was re-keyed on, the known-exploited ones apart (#5606).

    A per-device case's rows may carry no CVE (the signal named it in prose only): the case read adds
    these to its ``cve_ids`` / ``kev_cve_ids`` so a case keyed on a CVE never reads as CVE-less.
    """
    ids = [c.upper() for c in cves if c]
    record = {"cve_ids": ids, "kev_cve_ids": [c for c in ids if c in kev]}
    db.add(
        case_events.case_event(
            survivor.id,
            SYSTEM_ACTOR,
            case_relevance.CVE_RECORD_KIND,
            now,
            to_value=",".join(ids)[:300],
            reason="case re-keyed on its CVE by the duplicate sweep (#5606)",
            evidence=json.dumps(record),
        )
    )
