# SPDX-License-Identifier: Apache-2.0

"""#5572: the boot repair that folds the per-device patch cases of one CVE or fix, decisions included.

Before #5572 a side finding or a device signal could lose its CVE: one fix (an end-of-life runtime
removal) lived in one ``Patch <device>`` case per device, each with its own remediation card. S1 to S3
keep the CVE on new signals; this repair brings the open cases in line, once per
:data:`UPGRADE_REPAIR_VERSION`, at boot, with the rules of the #5558 decision repair
(``work_item_case_decision_fold.repair_case_decisions``):

1. **Fold.** Every vertical runs the duplicate sweep (``duplicate_merge.merge_open_duplicates``): an open
   per-device patch case whose signals name one CVE (structured, or in the evidence text of a side
   finding recorded before S1) joins the open case of that CVE; one naming one fix joins the case of
   that fix. The most urgent severity and the earliest SLA win; members, history and tickets follow.
2. **Decisions.** The folded cases' open cards are cancelled by the platform (``_platform_cancel``,
   never a person's cancel); the survivor's open remediation card is superseded the same way and the
   loop is asked once to file one decision naming every member device
   (``case_fold.supersede_after_fold``). A card a person answered is never touched, and nobody's
   answer is given for them.
3. **Accepted risk.** A per-device case closed ``accepted_risk`` is never folded: its devices stay
   accepted, their signals stay on it, so the survivor's new card never names them. The survivor gets
   one note naming each such device.

4. **Below-bar survivors (#5606, version ``5606``).** A survivor an earlier sweep re-keyed on a CVE
   scoping placed below the bar is folded again onto its relevant CVE or its fix; single-CVE cases one
   named fix closes become one case of that fix. The sweep reads relevance itself, so the same pass
   does both.

Version ``5572c`` (the end-to-end check on a deployment that ran ``5572``; after ``5606``) adds what a
fold made before the upgrade left behind:

5. **Stored signals.** A per-device vulnerability signal stored with no structured CVE gets the CVEs
   its case history (the side finding that recorded it) and its summary name, one row per CVE: the row
   keeps the CVE its summary names, each other CVE gets its own row keyed on it, so a later sighting
   no longer overwrites an earlier CVE (:func:`repair_signal_cves`). Runs first, so the folds read them.
6. **Re-keyed survivors.** A survivor of a per-device fold re-keyed on a CVE (it holds device keys and a
   CVE key) whose signals name the CVE of another open CVE case is folded into that case
   (:func:`refold_rekeyed_survivors`).
7. **Same fix on one device.** Open single-CVE patch cases whose signals name one plain fix and share
   a device fold into the oldest, keyed on the fix too: one case, one decision (:func:`fold_same_fix`).
8. **Stale cards.** An open survivor whose open remediation card names fewer devices than its member
   device keys has that card cancelled by the platform and the loop asked once for one naming every
   device (:func:`refresh_stale_cards`), whatever build folded it.

Version ``5572d`` (the end-to-end check of ``5572c``: its pass failed on every boot, so nothing of it was
kept) fixes the stale-card read and adds:

9. **Signals of a missing case.** A per-device vulnerability signal whose ``case_id`` is empty or names a
   case that no longer exists (a manual split or a merge made before the upgrade) is pointed back to the
   case that holds it as a ``signal:<id>`` member, else to the survivor a ``merge`` event names, then its
   CVE is repaired as any other (:func:`repoint_orphan_signals`).

Counts are logged with the marker, and per vertical. Idempotent: a folded case is gone, a repaired signal names its CVE, a
refreshed card names every device, so a second pass finds nothing. Recorded only when no vertical failed,
so the next boot continues.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.core.system_actor import SYSTEM_ACTOR

logger = logging.getLogger(__name__)

#: The repair version the boot run last ran for; a new rule bumps it so the next boot runs again.
#: #5987: ``5987`` re-runs it so each open folded control case is reconciled with its current control read
#: (recovered members closed, newly failing devices joined, the card superseded and asked again).
UPGRADE_REPAIR_VERSION = "5987"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:device-case-fold-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-device-case-fold-repair"
#: The counts the repair answers, summed over verticals.
COUNTS: tuple[str, ...] = (
    "verticals",
    "signals_repointed",
    "signals_repaired",
    "signals_split",
    "merged",
    "refolded",
    "same_fix_folded",
    "stale_cards",
    "superseded",
    "requested",
    "accepted_kept",
    "controls_reconciled",
    "errors",
)
#: The counts one vertical answers (the signal repair runs once, across verticals).
_VERTICAL_COUNTS: tuple[str, ...] = (
    "merged",
    "refolded",
    "same_fix_folded",
    "stale_cards",
    "superseded",
    "requested",
    "accepted_kept",
    "controls_reconciled",
)
#: #5987: the note a folded control case gets when the boot repair reconciled it with its control read.
CONTROL_RECONCILED_NOTE = (
    "Members reconciled with the current control read at upgrade (#5987): {changed} member(s) closed, "
    "reopened or joined; the open decision is filed again naming only the devices that read shows failing."
)
#: Why the repair folded a re-keyed per-device survivor into the open case of a CVE its devices name.
REFOLD_REASON = "per-device survivor re-keyed on another CVE, folded into the open case of its devices' CVE (#5572)"
#: Why the repair folded single-CVE patch cases of one device and one fix.
SAME_FIX_REASON = "single-CVE patch cases of one device closed by one fix (#5572, #5573)"
#: The note a survivor gets when its open card named fewer devices than its members.
STALE_CARD_NOTE = (
    "The open remediation decision named {named} of {total} member device(s) (folded before #5572): "
    "superseded by the platform, one decision naming every member device is filed again. "
    "Answers already given are kept."
)
#: The vulnerability trigger paths a per-device signal's CVEs are repaired on.
_VULNERABILITY_PATHS: tuple[str, ...] = ("new_vulnerability", "proven_exploitable")
#: The evidence field that records a repaired signal.
REPAIRED_FIELD = "cves_repaired"
#: The note a survivor gets for a device whose own case is an accepted risk.
ACCEPTED_NOTE = (
    "Device {device} stays an accepted risk on case {case_id} (#5572): its case is not folded into this one "
    "and its device is never asked again here."
)


async def note_accepted_devices(db: AsyncSession, vertical: str, now: datetime) -> int:
    """Note on each open CVE case the devices whose own per-device case is an accepted risk; how many (#5572).

    The accepted case keeps its state, its devices and their signals: nothing moves. Only the note is
    written, so a reader of the CVE case sees the device and why it is not on the card.
    """
    from app.services.ctem.cases import device_patch_folds
    from app.services.ctem.risks import case_events, case_keys
    from app.services.ctem.scoping import join_keys

    accepted = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical, CtemCase.state == "accepted_risk", CtemCase.demo.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    accepted = [c for c in accepted if device_patch_folds.is_device_patch_case(c)]
    if not accepted:
        return 0
    open_cases = list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical, CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    by_key: dict[tuple[uuid.UUID, str], CtemCase] = {}
    for case in open_cases:
        for key in join_keys.join_keys(case):
            by_key.setdefault((case.organization_id, case_keys.canonical_key(key)), case)
    device_cves, device_fixes = await device_patch_folds.device_patch_case_reads(db, accepted)
    noted = 0
    for case in accepted:
        cves = device_cves.get(case.id) or []
        keys = [f"patch:vulnerability/{cve.lower()}" for cve in cves]
        fix = device_fixes.get(case.id)
        if fix is not None:
            keys.append(fix.key)
        target = next((by_key[(case.organization_id, k)] for k in keys if (case.organization_id, k) in by_key), None)
        if target is None:
            continue
        devices = [k.removeprefix(case_keys.DEVICE_KEY_PREFIX) for k in case.keys or []]
        for device in devices:
            db.add(
                case_events.case_event(
                    target.id,
                    SYSTEM_ACTOR,
                    "note",
                    now,
                    reason=ACCEPTED_NOTE.format(device=device, case_id=case.id),
                )
            )
            noted += 1
    return noted


def _finding_cves(reason: str | None) -> list[str]:
    """The CVEs a ``side_finding`` event's finding names (its ``cves`` field, else its text), in order (pure)."""
    from app.services.ctem.cases import case_cves as ctem_case_cves

    try:
        finding = json.loads(reason or "")
    except ValueError:
        finding = reason or ""
    if isinstance(finding, dict):
        raw = finding.get("cves")
        named = [str(c).upper() for c in raw if isinstance(c, str)] if isinstance(raw, list) else []
        return list(dict.fromkeys([*named, *ctem_case_cves.text_cves(finding)]))
    return ctem_case_cves.text_cves(finding)


def signal_cve_plan(evidence: Any, history_cves: list[str], case_cves: list[str]) -> tuple[str, list[str]]:
    """``(the CVE the stored row keeps, [the CVEs that get a row of their own])`` (#5572, pure).

    A row that already names a CVE under its CVE keys is left alone (``("", [])``). Otherwise the row
    keeps the CVE its case history names (the side finding that recorded it), else the one CVE its case
    is keyed on, else the first CVE its summary names: the CVE it was opened for. Every other CVE its
    summary names is a sighting a later read wrote over it, and gets its own row.
    """
    from app.services.ctem.cases import case_cves as ctem_case_cves
    from app.services.ctem.signals.signals import evidence_cves

    if evidence_cves(evidence):
        return "", []
    summary = ctem_case_cves.text_cves(evidence)
    keep = (history_cves or (case_cves if len(case_cves) == 1 else []) or summary or [""])[0]
    if not keep:
        return "", []
    return keep, [c for c in summary if c != keep]


async def repoint_orphan_signals(db: AsyncSession, vertical: str) -> int:
    """Point each device vulnerability signal of a missing case back to the case of *vertical* holding it (#5572d).

    Read: the signals on a vulnerability path whose ``case_id`` is empty or names no stored case. Each is
    pointed to the case holding it as a ``signal:<id>`` member (a manual split moved it there), else to
    the survivor of the ``merge`` event naming its old case. Only a target of *vertical* is written, so
    the signal repair that follows reads it. Both reads join in SQL and load only the signals that have
    a target, never every case-less sighting the scope gate keeps, and bind no list of ids (asyncpg
    caps a statement at 32767 arguments). Answers how many.
    """
    from sqlalchemy import String, cast, or_
    from sqlalchemy.orm import aliased

    from app.models.ctem_case import CtemCaseIssue

    # Its own alias: the reads below join CtemCase for the target's vertical, which must not correlate.
    stored = aliased(CtemCase)
    orphan = (
        CtemSignal.subject_kind == "asset",
        CtemSignal.trigger_path.in_(_VULNERABILITY_PATHS),
        or_(CtemSignal.case_id.is_(None), ~exists().where(stored.id == CtemSignal.case_id)),
    )
    repointed = 0
    held = (
        await db.execute(
            select(CtemSignal, CtemCaseIssue.case_id)
            .join(
                CtemCaseIssue,
                (CtemCaseIssue.source == "signal") & (CtemCaseIssue.external_id == cast(CtemSignal.id, String)),
            )
            .join(CtemCase, CtemCase.id == CtemCaseIssue.case_id)
            .where(CtemCase.vertical == vertical, *orphan)
        )
    ).all()
    for signal, target in held:
        if signal.case_id != target:
            signal.case_id = target
            repointed += 1
    if repointed:
        await db.flush()
    merged = (
        await db.execute(
            select(CtemSignal, CtemCaseEvent.case_id)
            .join(
                CtemCaseEvent,
                (CtemCaseEvent.kind == "merge") & (CtemCaseEvent.from_value == cast(CtemSignal.case_id, String)),
            )
            .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
            .where(CtemCase.vertical == vertical, *orphan)
        )
    ).all()
    moved = 0
    for signal, target in merged:
        if signal.case_id != target:
            signal.case_id = target
            moved += 1
    if moved:
        await db.flush()
    return repointed + moved


async def repair_signal_cves(db: AsyncSession, vertical: str, now: datetime) -> dict[str, int]:
    """Give the stored per-device vulnerability signals of *vertical* their CVEs, one row per CVE (#5572).

    Read: the device signals on a vulnerability path linked to a case of *vertical* whose evidence
    names no CVE under its CVE keys. Each keeps the CVE :func:`signal_cve_plan` picks, written under
    ``cves`` with :data:`REPAIRED_FIELD`; each other CVE its summary names gets a new row keyed on the
    stored key and the CVE, state ``new`` and no case, so the scope gate decides it as any sighting
    (its relevance bar included) instead of it overwriting the CVE of the first. A row already holding
    that key is not written twice. Answers ``{"signals_repaired": n, "signals_split": m}``.
    """
    from app.services.ctem.risks import case_keys
    from app.services.ctem.scoping import pending_events

    rows: list[tuple[Any, Any]] = list(
        (
            await db.execute(
                select(CtemSignal, CtemCase.keys)
                .join(CtemCase, CtemCase.id == CtemSignal.case_id)
                .where(
                    CtemCase.vertical == vertical,
                    CtemSignal.subject_kind == "asset",
                    CtemSignal.trigger_path.in_(_VULNERABILITY_PATHS),
                )
            )
        ).tuples()
    )
    from app.services.ctem.signals.signals import evidence_cves

    rows = [(s, keys) for s, keys in rows if not evidence_cves(s.evidence)]
    out = {"signals_repaired": 0, "signals_split": 0}
    if not rows:
        return out
    refs = [f"signal:{s.id}" for s, _ in rows]
    history: dict[str, list[str]] = {}
    for issue, reason in (
        await db.execute(
            select(CtemCaseEvent.issue, CtemCaseEvent.reason).where(
                CtemCaseEvent.kind == "side_finding", CtemCaseEvent.issue.in_(refs)
            )
        )
    ).all():
        history[str(issue)] = list(dict.fromkeys([*history.get(str(issue), []), *_finding_cves(reason)]))
    for signal, keys in rows:
        case_cves = [
            k.removeprefix("patch:vulnerability/").upper()
            for k in (case_keys.canonical_key(k) for k in keys or [] if isinstance(k, str))
            if k.startswith("patch:vulnerability/cve-")
        ]
        keep, others = signal_cve_plan(signal.evidence, history.get(f"signal:{signal.id}", []), case_cves)
        if not keep:
            continue
        evidence = dict(signal.evidence or {})
        evidence["cves"] = [keep]
        evidence[REPAIRED_FIELD] = [keep, *others]
        signal.evidence = evidence
        out["signals_repaired"] += 1
        for cve in others:
            key = pending_events.bounded_key(f"{signal.dedupe_key}:{cve.lower()}")[:200]
            taken = await db.scalar(
                select(
                    exists().where(
                        CtemSignal.organization_id == signal.organization_id,
                        CtemSignal.recorded_by == signal.recorded_by,
                        CtemSignal.dedupe_key == key,
                    )
                )
            )
            if taken:
                continue
            db.add(
                CtemSignal(
                    organization_id=signal.organization_id,
                    trigger_path=signal.trigger_path,
                    lens=signal.lens,
                    source_provider=signal.source_provider,
                    source_external_id=signal.source_external_id,
                    subject_kind=signal.subject_kind,
                    subject_ref=signal.subject_ref,
                    subject_label=signal.subject_label,
                    observed_at=signal.observed_at,
                    first_seen_at=signal.last_seen_at or now,
                    last_seen_at=signal.last_seen_at or now,
                    evidence={**evidence, "cves": [cve], REPAIRED_FIELD: [keep, *others]},
                    dedupe_key=key,
                    state="new",
                    recorded_via=signal.recorded_via,
                    recorded_by=signal.recorded_by,
                    gate_attempted_at=now,
                )
            )
            out["signals_split"] += 1
    await db.flush()
    return out


def _age(case: Any) -> tuple[datetime, str]:
    from app.services.ctem.core import clock

    created = clock.as_utc(getattr(case, "created_at", None)) or datetime.max.replace(tzinfo=UTC)
    return created, str(case.id)


def _cve_keys(case: Any) -> list[str]:
    """The CVE ids *case* is keyed on (canonical ``patch:vulnerability/cve-...`` keys), upper case (pure)."""
    from app.services.ctem.risks import case_keys

    keys = (case_keys.canonical_key(k) for k in getattr(case, "keys", None) or [] if isinstance(k, str))
    found = [k.removeprefix("patch:vulnerability/").upper() for k in keys if k.startswith("patch:vulnerability/cve-")]
    return list(dict.fromkeys(found))


def _device_keys(case: Any) -> list[str]:
    from app.services.ctem.risks import case_keys

    return [k for k in getattr(case, "keys", None) or [] if isinstance(k, str) and k.startswith(case_keys.DEVICE_KEY_PREFIX)]


def is_rekeyed_survivor(case: Any) -> bool:
    """Whether *case* is a per-device fold survivor re-keyed on a CVE: device keys and a CVE key (pure)."""
    return getattr(case, "remediation_kind", None) == "patch" and bool(_device_keys(case)) and bool(_cve_keys(case))


def rekeyed_refolds(cases: list[Any], signal_cves: dict[Any, list[str]]) -> list[tuple[Any, list[Any]]]:
    """``(target CVE case, [re-keyed survivors])`` the repair folds (#5572 point 2, pure).

    A re-keyed survivor (:func:`is_rekeyed_survivor`) folds into the open patch case keyed on the CVE
    most of its signals name when that case is not itself a re-keyed survivor: a case the scope gate
    opened on its CVE, so that CVE passed the relevance bar. Ties go to the oldest such case; a survivor
    whose signals name no CVE with such a case, or only its own, stays.
    """
    ordered = sorted(cases, key=_age)
    by_cve: dict[str, Any] = {}
    for case in ordered:
        if getattr(case, "remediation_kind", None) == "patch" and not is_rekeyed_survivor(case):
            for cve in _cve_keys(case):
                by_cve.setdefault(cve, case)
    groups: dict[Any, list[Any]] = {}
    for case in ordered:
        if not is_rekeyed_survivor(case):
            continue
        named = [c for c in signal_cves.get(case.id) or [] if c in by_cve and by_cve[c].id != case.id]
        if not named:
            continue
        tally = {c: named.count(c) for c in dict.fromkeys(named)}
        best = max(tally.values())
        target = min((by_cve[c] for c, n in tally.items() if n == best), key=_age)
        groups.setdefault(target.id, [target]).append(case)
    return [(group[0], group[1:]) for group in groups.values()]


def same_fix_folds(
    cases: list[Any], reads: dict[Any, tuple[list[str], str | None, set[str]]]
) -> list[tuple[Any, list[Any], str]]:
    """``(survivor, [cases], fix key)``: single-CVE patch cases of one fix sharing a device (#5572 point 3, pure).

    *reads* maps a case id to ``(CVEs its signals name, the one fix key every signal names or None,
    its device refs)``. A patch case keyed on one CVE whose signals name one fix is grouped with every
    other such case of that fix it shares a device with (transitively); each group of two or more folds
    into its oldest case.
    """
    candidates = []
    for case in sorted(cases, key=_age):
        _cves, fix, devices = reads.get(case.id) or ([], None, set())
        if getattr(case, "remediation_kind", None) == "patch" and len(_cve_keys(case)) == 1 and fix and devices:
            candidates.append((case, fix, devices))
    folds: list[tuple[Any, list[Any], str]] = []
    by_fix: dict[str, list[tuple[Any, set[str]]]] = {}
    for case, fix, devices in candidates:
        by_fix.setdefault(fix, []).append((case, devices))
    for fix, members in by_fix.items():
        groups: list[tuple[list[Any], set[str]]] = []
        for case, devices in members:
            joined = [g for g in groups if g[1] & devices]
            merged_cases = [c for g in joined for c in g[0]] + [case]
            merged_devices = set(devices).union(*(g[1] for g in joined)) if joined else set(devices)
            groups = [g for g in groups if g not in joined] + [(merged_cases, merged_devices)]
        for group_cases, _ in groups:
            if len(group_cases) > 1:
                ordered = sorted(group_cases, key=_age)
                folds.append((ordered[0], ordered[1:], fix))
    return folds


async def _case_reads(
    db: AsyncSession, cases: list[CtemCase]
) -> dict[uuid.UUID, tuple[list[str], str | None, set[str]]]:
    """``{case id: (CVEs, common fix key or None, device refs)}`` from the signals of *cases*."""
    if not cases:
        return {}
    from types import SimpleNamespace

    from app.services.ctem.risks import case_keys
    from app.services.ctem.scoping import fix_resolution

    rows = (
        await db.execute(
            select(
                CtemSignal.case_id,
                CtemSignal.evidence,
                CtemSignal.subject_kind,
                CtemSignal.subject_ref,
                CtemSignal.subject_label,
            ).where(CtemSignal.case_id.in_([c.id for c in cases]))
        )
    ).all()
    cves: dict[uuid.UUID, list[str]] = {}
    fixes: dict[uuid.UUID, set[str | None]] = {}
    devices: dict[uuid.UUID, set[str]] = {}
    for case_id, evidence, kind, ref, label in rows:
        signal = SimpleNamespace(evidence=evidence, subject_kind=kind, subject_ref=ref, subject_label=label)
        cves[case_id] = list(dict.fromkeys([*cves.get(case_id, []), *case_keys.signal_cves(signal)]))
        fix = fix_resolution.device_fix_of(signal) if kind == "asset" else None
        fixes.setdefault(case_id, set()).add(fix.key if fix is not None else None)
        if kind == "asset" and ref:
            devices.setdefault(case_id, set()).add(str(ref).strip().lower())
    out: dict[uuid.UUID, tuple[list[str], str | None, set[str]]] = {}
    for case_id in {*cves, *fixes, *devices}:
        named = fixes.get(case_id) or set()
        common = next(iter(named)) if len(named) == 1 else None
        out[case_id] = (cves.get(case_id, []), common, devices.get(case_id, set()))
    return out


async def _open_cases(db: AsyncSession, vertical: str) -> list[CtemCase]:
    return list(
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.vertical == vertical, CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )


async def _fold_all(
    db: AsyncSession,
    vertical: str,
    folds: list[tuple[Any, list[Any], str | None]],
    reason: str,
    pending: Any,
    now: datetime,
    counts: dict[str, int],
) -> int:
    """Fold each ``(survivor, others, extra key)``, urgency kept, cards superseded; how many cases folded."""
    from app.services.ctem.cases import case_fold

    folded = 0
    for survivor, others, extra_key in folds:
        if not await case_fold.fold_keeping_urgency(db, survivor.organization_id, vertical, survivor, others, reason, now):
            continue
        if extra_key and extra_key not in (survivor.keys or []):
            survivor.keys = [*(survivor.keys or []), extra_key]
        await case_fold.supersede_after_fold(db, survivor, len(others), pending, now, counts)
        folded += len(others)
        pending.verticals.add(vertical)
        pending.frame(survivor, "merge", now)
    return folded


async def refold_rekeyed_survivors(
    db: AsyncSession, vertical: str, pending: Any, now: datetime, counts: dict[str, int]
) -> int:
    """Fold each re-keyed per-device survivor into the open case of its devices' CVE; how many (#5572)."""
    cases = await _open_cases(db, vertical)
    reads = await _case_reads(db, [c for c in cases if is_rekeyed_survivor(c)])
    folds: list[tuple[Any, list[Any], str | None]] = []
    by_org: dict[uuid.UUID, list[CtemCase]] = {}
    for case in cases:
        by_org.setdefault(case.organization_id, []).append(case)
    for org_cases in by_org.values():
        named = {cid: reads[cid][0] for cid in (c.id for c in org_cases) if cid in reads}
        folds += [(t, o, None) for t, o in rekeyed_refolds(org_cases, named)]
    return await _fold_all(db, vertical, folds, REFOLD_REASON, pending, now, counts)


async def fold_same_fix(db: AsyncSession, vertical: str, pending: Any, now: datetime, counts: dict[str, int]) -> int:
    """Fold the single-CVE patch cases of one fix that share a device, keyed on the fix too; how many (#5572)."""
    cases = [c for c in await _open_cases(db, vertical) if len(_cve_keys(c)) == 1]
    reads = await _case_reads(db, cases)
    folds: list[tuple[Any, list[Any], str | None]] = []
    by_org: dict[uuid.UUID, list[CtemCase]] = {}
    for case in cases:
        by_org.setdefault(case.organization_id, []).append(case)
    for org_cases in by_org.values():
        folds += [(s, o, fix) for s, o, fix in same_fix_folds(org_cases, reads)]
    return await _fold_all(db, vertical, folds, SAME_FIX_REASON, pending, now, counts)


def card_devices(item: Any, devices: list[str]) -> list[str]:
    """The *devices* the text of a decision card names (its title, ask and description), case-blind (pure)."""
    parts = [getattr(item, "title", None), getattr(item, "description", None)]
    ask = getattr(item, "ask", None)
    text_of = " ".join(str(p) for p in parts if p) + " " + (json.dumps(ask, default=str) if ask else "")
    folded = text_of.casefold()
    return [d for d in devices if d and d.casefold() in folded]


async def refresh_stale_cards(
    db: AsyncSession, vertical: str, pending: Any, now: datetime, counts: dict[str, int]
) -> int:
    """Supersede the open card of each fold survivor asked before its last fold that misses a device (#5572).

    A survivor holds device keys besides its CVE or fix key. Its open ``ctem:remediation:<id>`` card is
    stale when it was filed before the newest ``merge`` event of the case and names fewer of the
    case's devices (its device keys and device signals) than the case holds: the card is cancelled by
    the platform and the loop asked once (:func:`case_fold.supersede_after_fold`). A card a
    person answered is no longer open; a card a run holds is left to it. Answers how many cases.
    """
    from sqlalchemy import func

    from app.services.ctem.cases import case_fold
    from app.services.ctem.core import clock
    from app.services.ctem.risks import case_keys
    from app.services.ctem.scoping.stale_decisions import open_decisions

    survivors = [
        c for c in await _open_cases(db, vertical) if _device_keys(c) and len(c.keys or []) > len(_device_keys(c))
    ]
    if not survivors:
        return 0
    # #5572d: a Result is never handed to dict() (it has keys(), so dict() subscripts it and raises).
    last_merge: dict[Any, Any] = {
        case_id: at
        for case_id, at in (
            await db.execute(
                select(CtemCaseEvent.case_id, func.max(CtemCaseEvent.at))
                .where(CtemCaseEvent.kind == "merge", CtemCaseEvent.case_id.in_([c.id for c in survivors]))
                .group_by(CtemCaseEvent.case_id)
            )
        ).all()
    }
    reads = await _case_reads(db, survivors)
    refreshed = 0
    for case in survivors:
        merged_at = clock.as_utc(last_merge.get(case.id))
        if merged_at is None:
            continue
        devices = sorted(
            {k.removeprefix(case_keys.DEVICE_KEY_PREFIX).lower() for k in _device_keys(case)}
            | (reads.get(case.id) or ([], None, set()))[2]
        )
        if len(devices) < 2:
            continue
        stale = None
        for item in await open_decisions(db, str(case.id)):
            if str(getattr(item, "correlation_key", "") or "") != f"{case_fold.REMEDIATION_DECISION_PREFIX}{case.id}":
                continue
            filed = clock.as_utc(getattr(item, "created_at", None))
            named = card_devices(item, devices)
            if filed is not None and filed <= merged_at and len(named) < len(devices):
                stale = len(named)
                break
        if stale is None:
            continue
        note = STALE_CARD_NOTE.format(named=stale, total=len(devices))
        if await case_fold.supersede_after_fold(db, case, 0, pending, now, counts, note=note):
            refreshed += 1
    return refreshed


async def reconcile_control_cases(
    db: AsyncSession, vertical: str, pending: Any, now: datetime, counts: dict[str, int]
) -> int:
    """Re-decide each open folded control case on its current control read; how many changed (#5987).

    Members the read shows healthy close, members it lists again reopen, devices it newly lists join
    (:func:`control_members.record_control_members`); a case whose members changed has its open card
    superseded and the loop asked once, so the card never names a device the read shows healthy.
    """
    from app.services.ctem.cases import case_fold, control_cases, control_members
    from app.services.ctem.scoping import case_fix

    changed = 0
    for case in await _open_cases(db, vertical):
        key = control_cases.control_case_key(case)
        if key is None:
            continue
        fix = case_fix.CaseFix(key=key, kind="restore_control", title=case.title or "")
        moved = await control_members.record_control_members(db, case, fix, now=now)
        if not moved:
            continue
        changed += 1
        await case_fold.supersede_after_fold(
            db, case, moved, pending, now, counts, note=CONTROL_RECONCILED_NOTE.format(changed=moved)
        )
    return changed


async def repair_vertical(db: AsyncSession, vertical: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Repair one vertical (#5572): signals, folds, re-folds, same-fix folds, stale cards, accepted notes.

    The caller commits, then publishes ``out["pending"]``.
    """
    from app.services.ctem.cases import duplicate_merge
    from app.services.ctem.scoping import pending_events

    at = now or datetime.now(UTC)
    pending = pending_events.PendingEvents()
    counts: dict[str, int] = {}
    repointed = await repoint_orphan_signals(db, vertical)
    signals = await repair_signal_cves(db, vertical, at)
    merged = await duplicate_merge.merge_open_duplicates(db, vertical=vertical, events=pending, now=at, fold_counts=counts)
    await db.flush()
    refolded = await refold_rekeyed_survivors(db, vertical, pending, at, counts)
    await db.flush()
    same_fix = await fold_same_fix(db, vertical, pending, at, counts)
    await db.flush()
    stale = await refresh_stale_cards(db, vertical, pending, at, counts)
    accepted = await note_accepted_devices(db, vertical, at)
    await db.flush()
    controls = await reconcile_control_cases(db, vertical, pending, at, counts)
    await db.flush()
    return {
        "signals_repointed": repointed,
        **signals,
        "merged": merged,
        "refolded": refolded,
        "same_fix_folded": same_fix,
        "stale_cards": stale,
        "superseded": counts.get("superseded", 0),
        "requested": counts.get("requested", 0),
        "accepted_kept": accepted,
        "controls_reconciled": controls,
        "pending": pending,
    }


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM #5572 device case fold repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM #5572 device case fold repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#5572: fold the per-device patch cases of every vertical, once per version; never raises.

    One replica at a time (a session advisory lock); a run already recorded for
    :data:`UPGRADE_REPAIR_VERSION` is skipped. Each vertical commits on its own and publishes its case
    events. Recorded only when no vertical failed. Answers the summed counts.
    """
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish

    totals: dict[str, int] = dict.fromkeys(COUNTS, 0)
    try:
        if await _upgrade_done():
            logger.info("CTEM #5572 device case fold repair: marker %s already recorded, skipped", UPGRADE_MARKER_KEY)
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                logger.info("CTEM #5572 device case fold repair: another replica holds the lock, skipped")
                return totals
            try:
                verticals = sorted(
                    {v for v in (await lock_db.execute(select(CtemCase.vertical).distinct())).scalars() if v}
                )
                for vertical in verticals:
                    try:
                        async with async_session() as db:
                            out = await repair_vertical(db, vertical)
                            pending = out.pop("pending", None)
                            await db.commit()
                        await case_publish.publish_pending(pending)
                    except Exception as exc:  # one vertical never stops the pass
                        totals["errors"] += 1
                        logger.warning(
                            "CTEM #5572 device case fold repair of %s failed: %s",
                            vertical,
                            format_exception_message(exc),
                            exc_info=True,
                        )
                        continue
                    totals["verticals"] += 1
                    for name in ("signals_repointed", "signals_repaired", "signals_split", *_VERTICAL_COUNTS):
                        totals[name] += int(out.get(name) or 0)
                    logger.info(
                        "CTEM #5572 device case fold repair of %s: %s",
                        vertical,
                        {k: v for k, v in out.items() if isinstance(v, int)},
                    )
                if not totals["errors"]:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info(
            "CTEM #5572 device case fold repair at upgrade (marker %s, %s): %s",
            UPGRADE_MARKER_KEY,
            "recorded" if not totals["errors"] else "not recorded, the next boot retries",
            totals,
        )
    except Exception as exc:
        logger.error("CTEM #5572 device case fold repair at upgrade not run: %s", format_exception_message(exc))
    return totals
