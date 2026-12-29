# SPDX-License-Identifier: Apache-2.0

"""#4557: the boot repair of the cases OpenAEV notes, passive observations and orphan findings opened.

Before #4557 every OpenAEV finding reached the scope gate as a weakness: a Censys ``tls_findings``
text note, a passive lookup or a finding linked to nothing opened a P1 or P2 case per host. The gate
classifies them now (``ctem_scope_gate.finding_class``) and the case loop keys a weakness on its
family (``finding_families.finding_family_fix``); this repair brings the open cases in line, once per
:data:`UPGRADE_REPAIR_VERSION`, at boot:

1. **Read.** A member signal stored without ``finding_type`` or ``finding_observation`` is read again
   from OpenAEV (the finding, then its inject's source), at most :data:`MAX_READS_PER_ORG` per
   organization and boot; a finding OpenAEV no longer has is flagged ``finding_orphan``.
2. **Close.** A case whose every member is a note, a passive, an orphan or an unlinked finding closes
   ``not_relevant`` with the class named, its gate, validation and loop cards cancelled; a case whose
   gate waits for a person gets the close proposed in its history instead (#3802).
3. **Set aside.** A case whose weakness members share one family and whose other members are notes,
   passive, orphan or unlinked findings closes those other members on the case (issue closed, signal
   re-decided by its class) and keeps the weaknesses (``4557-2``).
4. **Fold.** A case whose members are weakness findings of one family takes the family key (the
   weakness tag or TLS-PQC id, never the host: ``finding_families.finding_family_of_value``), so the
   duplicate merge folds the per-host cases of one family into the oldest, titled from facts
   (``Key below transition floor on 12 hosts``).

A case with a member from another source, an unread finding or a weakness of several families is left
as is. Idempotent: a closed case leaves the selection, a folded case holds its family key already.
The run is recorded only when no finding was left unread, so the next boot continues.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The repair version the boot run last ran for; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "4644"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:openaev-finding-class-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-openaev-finding-class-repair"
#: Open cases one page reads; every page of an organization is read.
PAGE = 200
#: Findings one organization's boot run reads again from OpenAEV at most; the rest waits for the next boot.
MAX_READS_PER_ORG = 1000
#: The open states the repair may close: a case whose remediation a person chose is never moved.
REPAIR_STATES: tuple[str, ...] = ("new", "analyzing", "waiting_decision")
#: The finding classes that never open a case on their own: a case holding only them closes.
CLOSING_CLASSES: frozenset[str] = frozenset({"note", "passive", "orphan", "unlinked"})
#: The reason code written on the signals of a case the repair closed, and the history lead.
REASON_CODE = "finding_class_not_a_weakness"
LEAD = "OpenAEV finding class repair (#4557)"
#: The counts one organization's repair answers, summed over organizations at boot.
COUNTS: tuple[str, ...] = (
    "cases_read",
    "read",
    "gone",
    "unread",
    "closed",
    "proposed",
    "set_aside",
    "folded_keys",
    "merged",
    "retitled",
    "errors",
)


def is_finding_signal(row: Any) -> bool:
    """Whether *row* was recorded from an OpenAEV ``finding_created`` (pure)."""
    evidence = row.evidence if isinstance(getattr(row, "evidence", None), dict) else {}
    return (
        str(getattr(row, "source_provider", "") or "") == "openaev"
        and str(evidence.get("resource_type") or "").strip().lower() == "finding"
    )


def needs_read(evidence: Any) -> bool:
    """Whether a stored finding signal lacks the facts its class is decided on (pure)."""
    facts = evidence if isinstance(evidence, dict) else {}
    if facts.get("finding_orphan") is True:
        return False
    return not str(facts.get("finding_type") or "").strip() or not str(facts.get("finding_observation") or "").strip()


def signal_class(row: Any) -> str:
    """The class the gate gives a stored finding signal (``ctem_scope_gate.finding_class``), pure."""
    from app.services.ctem.scoping import scope_gate as gate
    from app.services.ctem.scoping.scope_gate_store import facts_of

    return gate.finding_class(facts_of(row))


def case_verdict(classes: list[str]) -> str | None:
    """``close`` when every member is a class that opens no case, ``fold`` when every member is a weakness,
    ``set_aside`` when the members are weaknesses plus classes that open no case (the latter leave the
    case, then it folds), else ``None`` (pure). An empty case or an unread member is left as is."""
    if not classes or "unread" in classes or "" in classes:
        return None
    if all(c in CLOSING_CLASSES for c in classes):
        return "close"
    if all(c == "weakness" for c in classes):
        return "fold"
    if all(c == "weakness" or c in CLOSING_CLASSES for c in classes):
        return "set_aside"
    return None


def is_set_aside(row: Any) -> bool:
    """Whether a stored signal was already taken off its case by this repair (pure)."""
    evidence = row.evidence if isinstance(getattr(row, "evidence", None), dict) else {}
    return evidence.get("rescoped") == REASON_CODE


def close_reason(classes: list[str]) -> str:
    """The history reason of a closed case: each class with its count, most frequent first (pure)."""
    from collections import Counter

    counted = Counter(classes)
    parts = [f"{n} {c}" for c, n in sorted(counted.items(), key=lambda kv: (-kv[1], kv[0]))]
    return "OpenAEV findings that open no case on their own: " + ", ".join(parts)


def family_key_of(rows: list[Any]) -> tuple[str, str] | None:
    """The family key and title the weakness members of one case share, ``None`` when they name several (pure)."""
    from app.services.ctem.scoping import finding_families

    fixes = [finding_families.finding_family_fix(r) for r in rows]
    keys = {f.key for f in fixes if f is not None}
    if len(keys) != 1 or any(f is None for f in fixes):
        return None
    first = next(f for f in fixes if f is not None)
    return first.key, first.title


async def _read_again(row: CtemSignal) -> str:
    """Read one stored finding again; answers ``read``, ``gone`` or ``unread``. Never raises."""
    from app.integrations.providers.openaev._common import parse_finding
    from app.services.ctem.cases.openaev_events import with_inject_source
    from app.services.ctem.repairs.openaev_finding_relabel import _integration_of, _read, relabelled
    from app.services.ctem.scoping.openaev_injects import GONE

    evidence = row.evidence if isinstance(row.evidence, dict) else {}
    integration_id = _integration_of(evidence)
    if not integration_id or not row.source_external_id:
        return "unread"
    try:
        body = await _read(integration_id, row.source_external_id)
    except Exception as exc:
        logger.warning("CTEM #4557 finding %s not read: %s", row.source_external_id, format_exception_message(exc))
        return "unread"
    if body is GONE:
        row.evidence = {**evidence, "finding_orphan": True}
        return "gone"
    finding = parse_finding(body) if isinstance(body, dict) else None
    if finding is None:
        return "unread"
    finding = await with_inject_source(integration_id, finding)
    from app.integrations.providers.openaev.deliveries import FINDING_CLASS_KEYS, finding_meta

    name, merged = relabelled(finding, evidence, row.subject_label)
    meta = finding_meta(finding)
    for key in FINDING_CLASS_KEYS:
        if key in meta:
            merged[key] = meta[key]
    row.subject_label = name
    row.evidence = merged
    return "read"


async def _cases(db: AsyncSession, organization_id: uuid.UUID, after: uuid.UUID | None) -> list[CtemCase]:
    statement = select(CtemCase).where(
        CtemCase.organization_id == organization_id,
        CtemCase.state.in_(REPAIR_STATES),
        CtemCase.demo.is_(False),
    )
    if after is not None:
        statement = statement.where(CtemCase.id > after)
    return list((await db.execute(statement.order_by(CtemCase.id).limit(PAGE))).scalars().all())


async def _close(db: AsyncSession, case: CtemCase, rows: list[CtemSignal], classes: list[str], at: datetime) -> str:
    """Close *case* ``not_relevant`` (or propose it when its gate waits); answers ``closed``, ``proposed`` or ``kept``."""
    from app.services.ctem.cases import case_asset_retire as retire
    from app.services.ctem.cases import cases as rules
    from app.services.ctem.cases.case_delete import cancel_case_work
    from app.services.ctem.cases.close_cancel import answer_open_evidence_requests
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.repairs.scope_gate_backfill import _open_members
    from app.services.ctem.risks import case_events
    from app.services.ctem.scoping import case_history, open_cases, same_upgrade
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    why = close_reason(classes)
    if await retire._gate_holds(db, case):
        # #4644: the close goes on the open decision as its recommended option, not only in the history.
        await retire.propose_close(
            db, case, reason=f"{LEAD}: {why}"[:300], evidence=LEAD, resolution=same_upgrade.NOT_RELEVANT, now=at
        )
        return "proposed"
    locked = await open_cases.locked_case(db, case.id)
    if locked is None or locked.state not in REPAIR_STATES:
        return "kept"
    open_rows = await _open_members(db, case.id)
    mine = {str(r.id) for r in rows}
    if any(not (m.source == SIGNAL_SOURCE and m.external_id in mine) for m in open_rows):
        return "kept"
    who = SYSTEM_ACTOR
    if rules.ends_validation_plan(bool(locked.validation_plan), "resolved", same_upgrade.NOT_RELEVANT):
        locked.validation_plan = False
        db.add(case_events.case_event(locked.id, who, "note", at, reason=f"{rules.VALIDATION_PLAN_ENDED}: {LEAD}, {why}"[:2000]))
    for member in open_rows:
        member.open = False
        db.add(
            case_events.case_event(
                locked.id,
                who,
                "issue_closed",
                at,
                issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                evidence=LEAD,
                reason=why[:300],
            )
        )
    db.add(case_history.transition(locked, "resolved", at, reason=why[:300], evidence=f"{LEAD}; {at.isoformat()}", actor=who))
    locked.resolution_kind = same_upgrade.NOT_RELEVANT
    await cancel_case_work(
        db,
        locked,
        item_result=f"Cancelled: CTEM case {locked.id} closed as not relevant ({REASON_CODE}: {why}).",
        timer_outcome=f"cancelled: CTEM case {locked.id} closed as not relevant ({REASON_CODE})",
        now=at,
        count_decision=True,
    )
    await answer_open_evidence_requests(db, locked, now=at)
    _redecide(rows, classes, at)
    return "closed"


def _redecide(rows: list[CtemSignal], classes: list[str], at: datetime) -> None:
    """Free each signal's key and record the class it was taken off its case for."""
    from app.services.ctem.cases import case_rescope as rescope
    from app.services.ctem.scoping import scope_gate as gate

    for row, found in zip(rows, classes, strict=True):
        old = str(row.dedupe_key)
        row.dedupe_key = rescope._rekeyed(old, at)
        row.evidence = {**(row.evidence if isinstance(row.evidence, dict) else {}), "rescoped": REASON_CODE, "key": old}
        row.decision = {
            **(row.decision if isinstance(row.decision, dict) else {}),
            "reason_code": gate.FINDING_CLASS_CODES.get(found, REASON_CODE),
            "decided_at": at.isoformat(),
            "backfill": {"by": REASON_CODE, "finding_class": found},
        }
        row.updated_at = at


async def _set_aside(
    db: AsyncSession, case: CtemCase, rows: list[CtemSignal], classes: list[str], at: datetime
) -> bool:
    """Close on *case* the members of *rows* (notes, passive, orphan, unlinked) and re-decide them by class.

    The case itself stays open with its weakness members. Answers whether anything was set aside.
    """
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.repairs.scope_gate_backfill import _open_members
    from app.services.ctem.risks import case_events
    from app.services.ctem.scoping import open_cases
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    if not rows:
        return False
    locked = await open_cases.locked_case(db, case.id)
    if locked is None or locked.state not in REPAIR_STATES:
        return False
    why = close_reason(classes)
    mine = {str(r.id) for r in rows}
    for member in await _open_members(db, case.id):
        if member.source == SIGNAL_SOURCE and member.external_id in mine:
            member.open = False
            db.add(
                case_events.case_event(
                    locked.id,
                    SYSTEM_ACTOR,
                    "issue_closed",
                    at,
                    issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                    evidence=LEAD,
                    reason=f"Set aside: {why}"[:300],
                )
            )
    _redecide(rows, classes, at)
    return True


async def _fold_key(db: AsyncSession, case: CtemCase, rows: list[CtemSignal]) -> bool:
    """Give *case* the family key its weakness members share; answers whether it changed."""
    from app.services.ctem.scoping import open_cases

    found = family_key_of(rows)
    if found is None:
        return False
    key, title = found
    if key in (case.keys or []):
        return False
    await open_cases.hold_key_lock(db, case.organization_id, case.vertical, key)
    if not await open_cases.add_keys(db, case, key):
        return False
    old = case.title or ""
    case.title = title
    if old != title:
        from app.services.ctem.cases.decision_titles import refresh_open_decisions

        await refresh_open_decisions(db, case.id, old, title)
    return True


async def repair_organization(
    db: AsyncSession, organization_id: uuid.UUID, *, now: datetime | None = None, max_reads: int = MAX_READS_PER_ORG
) -> dict[str, Any]:
    """One organization's open cases read, classified, closed or folded. The caller commits, then publishes ``pending``."""
    from app.services.ctem.cases import case_topics, duplicate_merge
    from app.services.ctem.repairs.scope_gate_backfill import _members
    from app.services.ctem.scoping import pending_events

    at = now or datetime.now(UTC)
    counts: dict[str, Any] = dict.fromkeys(COUNTS, 0)
    pending = pending_events.PendingEvents()
    reads = 0
    verticals: set[str] = set()
    after: uuid.UUID | None = None
    while True:
        cases = await _cases(db, organization_id, after)
        if not cases:
            break
        after = cases[-1].id
        members = await _members(db, [c.id for c in cases])
        for case in cases:
            rows = [r for r in members.get(case.id, []) if not is_set_aside(r)]
            if not rows or not all(is_finding_signal(r) for r in rows):
                continue
            counts["cases_read"] += 1
            try:
                async with db.begin_nested():
                    for row in rows:
                        if needs_read(row.evidence):
                            if reads >= max_reads:
                                counts["unread"] += 1
                                continue
                            reads += 1
                            outcome = await _read_again(row)
                            counts[outcome] += 1
                    classes = [signal_class(r) for r in rows]
                    verdict = case_verdict(classes)
                    if verdict == "close":
                        done = await _close(db, case, rows, classes, at)
                        if done == "closed":
                            counts["closed"] += 1
                            pending.add(
                                case_topics.CASE_RESOLVED,
                                pending_events.case_data(case),
                                pending_events.event_id_of(case_topics.CASE_RESOLVED, case, f"finding-class-repair:{at.isoformat()}"),
                            )
                            pending.verticals.add(case.vertical)
                            pending.frame(case, "state", at)
                        elif done == "proposed":
                            counts["proposed"] += 1
                    elif verdict == "set_aside":
                        weak = [r for r, c in zip(rows, classes, strict=True) if c == "weakness"]
                        aside = [(r, c) for r, c in zip(rows, classes, strict=True) if c != "weakness"]
                        if family_key_of(weak) is not None and await _set_aside(
                            db, case, [r for r, _ in aside], [c for _, c in aside], at
                        ):
                            counts["set_aside"] += len(aside)
                            if await _fold_key(db, case, weak):
                                counts["folded_keys"] += 1
                            verticals.add(case.vertical)
                    elif verdict == "fold" and await _fold_key(db, case, rows):
                        counts["folded_keys"] += 1
                        verticals.add(case.vertical)
            except Exception as exc:  # one case never stops the pass
                counts["errors"] += 1
                logger.warning("CTEM #4557 repair of case %s failed: %s", case.id, format_exception_message(exc))
        if len(cases) < PAGE:
            break
    await db.flush()
    for vertical in sorted(verticals):
        counts["merged"] += await duplicate_merge.merge_open_duplicates(db, vertical=vertical, events=pending, now=at)
    if verticals:
        counts["retitled"] = await _retitle_families(db, organization_id)
    await db.flush()
    counts["pending"] = pending
    return counts


async def _retitle_families(db: AsyncSession, organization_id: uuid.UUID) -> int:
    """Count the hosts of every open weakness family case in its title; answers how many changed."""
    from app.services.ctem.cases import family_titles

    rows = (
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.organization_id == organization_id,
                    CtemCase.state.in_(REPAIR_STATES),
                    CtemCase.demo.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    changed = 0
    for case in rows:
        if not any(family_titles.is_finding_family_key(k) for k in case.keys or []):
            continue
        before = case.title
        await family_titles.retitle_finding_family(db, case)
        changed += int(case.title != before)
    return changed


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM #4557 finding class repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM #4557 finding class repair: marker not written (%s)", format_exception_message(exc))


def repair_complete(totals: dict[str, int]) -> bool:
    """#4557: whether a repair pass may record its marker: nothing left unread and no case in error."""
    return not totals.get("unread") and not totals.get("errors")


async def run_upgrade_repair() -> dict[str, int]:
    """#4557: classify, close and fold the open OpenAEV finding cases of every organization, once per version.

    One replica at a time (a session advisory lock); a run already recorded for
    :data:`UPGRADE_REPAIR_VERSION` is skipped. Each organization commits on its own and publishes its
    case events. Recorded only when no finding was left unread and no case failed to repair, so the
    next boot continues. Never raises; answers the summed counts.
    """
    from app.core.database import async_session
    from app.models.organization import Organization
    from app.services.ctem.cases import case_publish

    names = COUNTS
    totals: dict[str, int] = {"organizations": 0, **dict.fromkeys(names, 0)}
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                org_ids = list((await lock_db.execute(select(Organization.id))).scalars())
                for org_id in org_ids:
                    async with async_session() as db:
                        out = await repair_organization(db, org_id)
                        pending = out.pop("pending", None)
                        await db.commit()
                    await case_publish.publish_pending(pending)
                    totals["organizations"] += 1
                    for name in names:
                        totals[name] += int(out.get(name) or 0)
                if repair_complete(totals):
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4557 OpenAEV finding class repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM #4557 OpenAEV finding class repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "CLOSING_CLASSES",
    "case_verdict",
    "close_reason",
    "family_key_of",
    "is_set_aside",
    "needs_read",
    "repair_complete",
    "repair_organization",
    "run_upgrade_repair",
]
