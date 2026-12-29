# SPDX-License-Identifier: Apache-2.0

"""Which cases on the patches of one device fold together."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_cves
from app.services.ctem.core import clock
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import case_fix, case_relevance, fix_resolution, same_upgrade


def is_device_patch_case(case: Any) -> bool:
    """Whether *case* is a patch case keyed on a device alone (``patch:asset/...`` keys only, #5409, pure)."""
    keys = list(case.keys or [])
    return (
        getattr(case, "remediation_kind", None) == "patch"
        and bool(keys)
        and all(k.startswith("patch:asset/") for k in keys)
    )


async def device_patch_case_reads(
    db: AsyncSession, cases: list[CtemCase]
) -> tuple[dict[uuid.UUID, list[str]], dict[uuid.UUID, case_fix.CaseFix]]:
    """``({case id: [CVE, ...]}, {case id: fix})`` of the per-device patch cases, from their signals.

    The first map holds the distinct CVEs the signals of each case name (#5409); the second the one
    fix every signal of a case names (:func:`device_fix_of`, #5558), absent when one names none or
    two signals name different fixes.
    """
    if not cases:
        return {}, {}
    from types import SimpleNamespace

    rows = (
        await db.execute(
            select(CtemSignal.case_id, CtemSignal.evidence, CtemSignal.subject_ref, CtemSignal.subject_label).where(
                CtemSignal.case_id.in_([c.id for c in cases])
            )
        )
    ).all()
    found: dict[uuid.UUID, list[str]] = {}
    fixes: dict[uuid.UUID, list[case_fix.CaseFix | None]] = {}
    for case_id, evidence, ref, label in rows:
        signal = SimpleNamespace(evidence=evidence, subject_ref=ref, subject_label=label, subject_kind="asset")
        # #5572: a side finding recorded before S1 names its CVE in the evidence text only.
        named = case_keys.signal_cves(signal) or case_cves.text_cves(evidence)
        found[case_id] = list(dict.fromkeys([*found.get(case_id, []), *named]))
        fixes.setdefault(case_id, []).append(fix_resolution.device_fix_of(signal))
    common: dict[uuid.UUID, case_fix.CaseFix] = {}
    for case_id, named_fixes in fixes.items():
        keys = {f.key if f is not None else None for f in named_fixes}
        first = named_fixes[0]
        if first is not None and len(keys) == 1:
            common[case_id] = first
    return found, common


def _case_age(case: Any) -> tuple[datetime, str]:
    created = clock.as_utc(getattr(case, "created_at", None)) or datetime.max.replace(tzinfo=UTC)
    return created, str(case.id)


def relevant_cves(
    named: list[str], below_bar: frozenset[str] | set[str], kev: frozenset[str] | set[str] = frozenset()
) -> list[str]:
    """*named* without the CVEs scored below the bar, the known-exploited ones first, order kept (#5606, pure)."""
    kept = [c for c in named if c not in below_bar]
    return [c for c in kept if c in kev] + [c for c in kept if c not in kev]


def is_below_bar_survivor(case: Any, below_bar: frozenset[str] | set[str]) -> bool:
    """Whether *case* is a per-device patch case an earlier sweep re-keyed on a below-bar CVE (#5606, pure).

    Before #5606 the #5409 fold re-keyed the oldest per-device case on whichever single CVE its signals
    still named, scored or not: such a case holds device keys and CVE keys only, every CVE of them
    below the bar (no fix key). It is folded again like a per-device case.
    """
    if not below_bar or getattr(case, "remediation_kind", None) != "patch":
        return False
    keys = [k for k in case.keys or [] if isinstance(k, str)]
    devices = [k for k in keys if k.startswith(case_keys.DEVICE_KEY_PREFIX)]
    others = [k for k in keys if not k.startswith(case_keys.DEVICE_KEY_PREFIX)]
    cves = [case_keys.cve_of_key(k) for k in others]
    return bool(devices) and bool(others) and all(c is not None and c in below_bar for c in cves)


def fold_candidate(case: Any, below_bar: frozenset[str] | set[str] = frozenset()) -> bool:
    """A per-device patch case (#5409), or one an earlier sweep re-keyed on a below-bar CVE (#5606, pure)."""
    return is_device_patch_case(case) or is_below_bar_survivor(case, below_bar)


def device_patch_folds(
    cases: list[Any],
    device_cves: dict[Any, list[str]],
    below_bar: frozenset[str] | set[str] = frozenset(),
    kev: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[Any, list[Any], str]]:
    """``(survivor, [per-device patch cases], CVE)`` the sweep folds (#5409, pure).

    A per-device patch case (:func:`fold_candidate`) whose signals name exactly one CVE that passed
    scoping (the case row records none: the CVE is read from its signals; #5606: a CVE in *below_bar*
    is never a fold target, so a case naming one relevant CVE beside below-bar ones still qualifies)
    joins the open patch case keyed on that CVE (the oldest when several hold it). With no such case,
    two or more per-device cases of one CVE fold into the oldest of them, which the caller re-keys on
    the CVE. One naming two relevant CVEs or none stays as it is (the fix fold may take it).
    """
    by_cve: dict[str, Any] = {}
    for case in sorted(cases, key=_case_age):
        for key in case.keys or []:
            canonical = case_keys.canonical_key(key)
            if canonical.startswith("patch:vulnerability/cve-") and not fold_candidate(case, below_bar):
                by_cve.setdefault(canonical, case)
    groups: dict[str, list[Any]] = {}
    for case in sorted(cases, key=_case_age):
        if not fold_candidate(case, below_bar):
            continue
        named = relevant_cves(device_cves.get(case.id) or [], below_bar, kev)
        if len(named) != 1:
            continue
        groups.setdefault(named[0], []).append(case)
    folds: list[tuple[Any, list[Any], str]] = []
    for cve, devices in groups.items():
        target = by_cve.get(f"patch:vulnerability/{cve.lower()}")
        if target is not None:
            folds.append((target, devices, cve))
        elif len(devices) > 1:
            folds.append((devices[0], devices[1:], cve))
    return folds


def device_fix_folds(
    cases: list[Any],
    device_cves: dict[Any, list[str]],
    device_fixes: dict[Any, case_fix.CaseFix],
    below_bar: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[Any, list[Any], case_fix.CaseFix]]:
    """``(survivor, [per-device patch cases], fix)`` the sweep folds (#5558, pure).

    A per-device patch case (:func:`fold_candidate`) whose signals name two CVEs or more and
    one common named fix (*device_fixes*, read from its signals) joins the open case keyed on that
    fix (the oldest when several hold it). With no such case, two or more per-device cases of one fix
    fold into the oldest of them, which the caller re-keys and retitles on the fix. A case naming one
    relevant CVE (the #5409 fold) or no common fix stays as it is. #5606: a case whose CVEs were all
    scored below the bar (*below_bar*) joins its fix's case too, never a case keyed on such a CVE.
    """
    ordered = sorted(cases, key=_case_age)
    by_key: dict[str, Any] = {}
    for case in ordered:
        for key in case.keys or []:
            if key.startswith(fix_resolution.FIX_KEY_PREFIX):
                by_key.setdefault(key, case)
    groups: dict[str, list[Any]] = {}
    fix_of_key: dict[str, case_fix.CaseFix] = {}
    for case in ordered:
        fix = device_fixes.get(case.id)
        if fix is None or not fold_candidate(case, below_bar):
            continue
        named = device_cves.get(case.id) or []
        # A case of one relevant CVE is the #5409 fold's, unless it also names a below-bar CVE (#5606):
        # then the CVE fold found no open case of the relevant CVE and the fix is the next target.
        if not named or (len(relevant_cves(named, below_bar)) == 1 and not set(named) & set(below_bar)):
            continue
        groups.setdefault(fix.key, []).append(case)
        fix_of_key.setdefault(fix.key, fix)
    folds: list[tuple[Any, list[Any], case_fix.CaseFix]] = []
    for key, devices in groups.items():
        target = by_key.get(key)
        others = [d for d in devices if d is not target]
        if target is not None and others:
            folds.append((target, others, fix_of_key[key]))
        elif target is None and len(devices) > 1:
            folds.append((devices[0], devices[1:], fix_of_key[key]))
    return folds


def is_single_cve_case(case: Any) -> str | None:
    """The CVE of an open patch case keyed on one CVE (device and fix keys aside), else ``None`` (#5606, pure)."""
    if getattr(case, "remediation_kind", None) != "patch":
        return None
    keys = [k for k in case.keys or [] if isinstance(k, str) and not k.startswith(case_keys.DEVICE_KEY_PREFIX)]
    cves = {c for k in keys if (c := case_keys.cve_of_key(k))}
    if len(cves) != 1 or any(case_keys.cve_of_key(k) is None and not k.startswith(fix_resolution.FIX_KEY_PREFIX) for k in keys):
        return None
    return next(iter(cves))


def cve_fix_folds(
    cases: list[Any],
    case_fixes: dict[Any, case_fix.CaseFix],
    below_bar: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[Any, list[Any], case_fix.CaseFix]]:
    """``(survivor, [single-CVE cases], fix)``: the single-CVE cases one named fix closes, folded (#5606, pure).

    An open patch case keyed on one CVE that passed scoping (:func:`is_single_cve_case`, CVE-keyed
    cases included) whose signals name one common fix (*case_fixes*) joins the open case holding that
    fix's key (the oldest); with none, the cases of one fix fold into the oldest of them, which the
    caller re-keys and retitles on the fix. One CVE per case: a fix spanning several CVEs is one case.
    """
    ordered = sorted(cases, key=_case_age)
    by_key: dict[str, Any] = {}
    for case in ordered:
        for key in case.keys or []:
            if isinstance(key, str) and key.startswith(fix_resolution.FIX_KEY_PREFIX):
                by_key.setdefault(key, case)
    groups: dict[str, list[Any]] = {}
    fix_of_key: dict[str, case_fix.CaseFix] = {}
    for case in ordered:
        cve = is_single_cve_case(case)
        fix = case_fixes.get(case.id)
        if cve is None or cve in below_bar or fix is None:
            continue
        groups.setdefault(fix.key, []).append(case)
        fix_of_key.setdefault(fix.key, fix)
    folds: list[tuple[Any, list[Any], case_fix.CaseFix]] = []
    for key, members in groups.items():
        target = by_key.get(key) or members[0]
        others = [c for c in members if c is not target]
        if others:
            folds.append((target, others, fix_of_key[key]))
    return folds


async def cve_case_fix_reads(db: AsyncSession, cases: list[CtemCase]) -> dict[uuid.UUID, case_fix.CaseFix]:
    """``{case id: fix}``: the one fix the signals of a single-CVE case name (#5606).

    A signal naming no fix (an advisory, a software read) is not counted; two signals naming
    different fixes leave the case out.
    """
    if not cases:
        return {}
    from types import SimpleNamespace

    ids = {c.id for c in cases}
    rows = (
        await db.execute(
            select(CtemSignal.case_id, CtemSignal.evidence, CtemSignal.subject_ref, CtemSignal.subject_label).where(
                CtemSignal.case_id.in_(list(ids))
            )
        )
    ).all()
    fixes: dict[uuid.UUID, dict[str, case_fix.CaseFix]] = {}
    for case_id, evidence, ref, label in rows:
        if case_id not in ids:
            continue
        fix = fix_resolution.device_fix_of(
            SimpleNamespace(evidence=evidence, subject_ref=ref, subject_label=label, subject_kind="asset")
        )
        if fix is not None:
            fixes.setdefault(case_id, {}).setdefault(fix.key, fix)
    return {case_id: next(iter(named.values())) for case_id, named in fixes.items() if len(named) == 1}


async def below_bar_cves(db: AsyncSession, organization_id: uuid.UUID, vertical: str) -> frozenset[str]:
    """The CVEs of one organization that scoping placed below the bar (#5606).

    A CVE is below the bar when a patch case keyed on it was closed ``not_relevant``, or when the
    newest relevance record of a case keyed on it says not relevant (or, with no verdict, scores
    under its bar); a CVE any case records as relevant is never below the bar.
    """
    below: set[str] = set()
    relevant: set[str] = set()
    closed = (
        (
            await db.execute(
                select(CtemCase).where(
                    CtemCase.organization_id == organization_id,
                    CtemCase.vertical == vertical,
                    CtemCase.resolution_kind == same_upgrade.NOT_RELEVANT,
                )
            )
        )
        .scalars()
        .all()
    )
    for case in closed:
        if getattr(case, "resolution_kind", None) != same_upgrade.NOT_RELEVANT:
            continue
        below.update(c for k in case.keys or [] if (c := case_keys.cve_of_key(k)))
    records = (
        (
            await db.execute(
                select(CtemCaseEvent)
                .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
                .where(
                    CtemCase.organization_id == organization_id,
                    CtemCase.vertical == vertical,
                    CtemCaseEvent.kind == case_relevance.RELEVANCE_KIND,
                )
                .order_by(CtemCaseEvent.at.asc())
            )
        )
        .scalars()
        .all()
    )
    from app.services.ctem.cases.case_scoping_origin import merged_from

    newest: dict[Any, dict[str, Any]] = {}
    # #6450: a case's own records come after those of the cases folded into it, so its own newest holds.
    for row in sorted(records, key=lambda r: merged_from(r) is None):
        if getattr(row, "kind", None) != case_relevance.RELEVANCE_KIND:
            continue
        record = case_relevance.relevance_of(getattr(row, "evidence", None))
        if record is not None:
            newest[row.case_id] = record
    if newest:
        keyed = (await db.execute(select(CtemCase).where(CtemCase.id.in_(list(newest))))).scalars().all()
        for case in keyed:
            record = newest.get(case.id)
            if record is None:
                continue
            score, bar, verdict = record.get("score"), record.get("bar"), record.get("relevant")
            if verdict is None and isinstance(score, (int, float)) and isinstance(bar, (int, float)):
                verdict = score >= bar
            if verdict is None:
                continue
            cves = {c for k in case.keys or [] if (c := case_keys.cve_of_key(k))}
            (relevant if verdict else below).update(cves)
    return frozenset(below - relevant)


async def device_related_reads(
    db: AsyncSession, cases: list[CtemCase]
) -> tuple[dict[uuid.UUID, list[str]], dict[uuid.UUID, case_fix.CaseFix], frozenset[str]]:
    """``(related CVEs, related fix, KEV CVEs)`` of the per-device cases, from every signal of their devices (#5606).

    A device's signals filed on its other cases name the CVEs a stored row lost (before #5593 a
    sighting kept only the latest CVE): *related CVEs* lists them per case, *related fix* the one fix
    they name. *KEV CVEs* are the CVEs a signal of these devices flags known exploited.
    """
    if not cases:
        return {}, {}, frozenset()
    from types import SimpleNamespace


    ids = {c.id for c in cases}
    device_of: dict[str, set[uuid.UUID]] = {}
    for case in cases:
        for key in case.keys or []:
            if isinstance(key, str) and key.startswith(case_keys.DEVICE_KEY_PREFIX):
                device_of.setdefault(key.removeprefix(case_keys.DEVICE_KEY_PREFIX).casefold(), set()).add(case.id)
    statement = select(CtemSignal.case_id, CtemSignal.evidence, CtemSignal.subject_ref, CtemSignal.subject_label)
    if device_of:
        statement = statement.where(
            or_(
                CtemSignal.case_id.in_(list(ids)),
                (CtemSignal.subject_kind == "asset") & func.lower(CtemSignal.subject_ref).in_(list(device_of)),
            )
        )
    else:
        statement = statement.where(CtemSignal.case_id.in_(list(ids)))
    rows = (await db.execute(statement)).all()
    related: dict[uuid.UUID, list[str]] = {}
    fixes: dict[uuid.UUID, dict[str, case_fix.CaseFix]] = {}
    kev: set[str] = set()
    for case_id, evidence, ref, label in rows:
        signal = SimpleNamespace(evidence=evidence, subject_ref=ref, subject_label=label, subject_kind="asset")
        named = case_keys.signal_cves(signal) or case_cves.text_cves(evidence)
        if isinstance(evidence, dict) and (evidence.get("kev") is True or evidence.get("cisa_kev") is True):
            kev.update(named)
        if case_id is None or case_id in ids:
            continue
        owners = device_of.get(str(ref or "").casefold(), set())
        fix = fix_resolution.device_fix_of(signal)
        for owner in owners:
            related[owner] = list(dict.fromkeys([*related.get(owner, []), *named]))
            if fix is not None:
                fixes.setdefault(owner, {}).setdefault(fix.key, fix)
    common = {owner: next(iter(named.values())) for owner, named in fixes.items() if len(named) == 1}
    return related, common, frozenset(kev)
