# SPDX-License-Identifier: Apache-2.0

"""Joining a signal to an open case."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import case_versions, fixed_version, primary_assets, signal_facts
from app.services.ctem.assets.signal_facts import CVE_ID
from app.services.ctem.core.folded_text import fold
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import (
    accepted_sightings,
    admission,
    advisory_members,
    case_relevance,
    fix_resolution,
    join_facts,
    named_updates,
    opening_pause,
    pending_events,
    person_choice,
    scope_gate,
    stale_decisions,
)
from app.services.ctem.scoping import join_keys as ctem_join_keys
from app.services.ctem.scoping import open_cases as ctem_open_cases
from app.services.ctem.signals.case_link import SIGNAL_SOURCE


def signal_member_assets(signal: Any) -> list[str]:
    """The folded inventory assets *signal* would bring to a case (#6328, pure).

    The assets its gate decision proved (:func:`ctem_primary_assets.decision_assets`, a name-only hop
    left out) and the assets its evidence names.
    """
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    names = [
        *primary_assets.decision_assets(getattr(signal, "decision", None)),
        *signal_facts.evidence_values(evidence, ctem_join_keys.ASSET_KEYS),
    ]
    return list(dict.fromkeys(fold(n) for n in names if fold(n)))


async def upgrade_join_refused(db: AsyncSession, signal: Any, case: Any) -> bool:
    """Whether *signal* must not join the upgrade *case* its fix key found (#6328).

    An ``upgrade:<vendor>/<product>`` case is one product's upgrade: a signal joins it only when one of
    its assets (:func:`signal_member_assets`) runs that product, as the inventory reads it
    (``case_versions.running_asset_names``: software rows or the OS family). A CVE shared with
    another product (a hardware SKU, a repository reached by a name match) never makes a member alone.
    Doubt never refuses: a case that is not an upgrade case, a dependency signal (a package in a
    repository: Dependabot, Aikido, a language package CVE, whose asset is the repository the inventory
    lists no software row for), a signal that names no asset, or a case whose running assets cannot be
    read (no product label, inventory unreadable) joins as before.
    """
    if getattr(case, "remediation_kind", None) != "upgrade" or _dependency_signal(signal):
        return False
    if not signal_member_assets(signal):
        return False

    return runs_none_of(signal, await case_versions.running_asset_names(db, case))


def runs_none_of(signal: Any, running: Any) -> bool:
    """Whether none of *signal*'s assets is among *running*, the assets running an upgrade case's product (#6328, pure).

    The assets are :func:`signal_member_assets`. False on doubt: a dependency signal, a signal that names
    no asset, or no running asset read.
    """
    if _dependency_signal(signal):
        return False
    assets = signal_member_assets(signal)
    folded = {fold(n) for n in running or ()} - {""}
    if not assets or not folded:
        return False
    return not any(a in folded for a in assets)


def _dependency_signal(signal: Any) -> bool:
    """Whether *signal* reports a package of a repository rather than a product an asset runs (#6328, pure)."""
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    fix = evidence.get("case_fix")
    if isinstance(fix, dict) and fix.get("language_package"):
        return True
    return any(str(evidence.get(k) or "").strip() for k in ("affected_package", "repository"))


def cve_case_keys(signal: Any) -> set[str]:
    """The ``patch:vulnerability/<cve>`` keys of the CVEs *signal* names, canonical (#5760, pure).

    Read from its fix key and its evidence and subject (:func:`signal_cves`).
    """
    fix_key = str(getattr(fix_resolution.fix_of(signal), "key", "") or "")
    cves = [*case_keys.signal_cves(signal), *(m.group(0).upper() for m in CVE_ID.finditer(fix_key))]
    return {case_keys.canonical_key(f"patch:vulnerability/{cve}") for cve in cves}


def _covers_cve(case: CtemCase, wanted: set[str]) -> bool:
    """Whether *case* is an open patch case keyed on one of the CVE keys *wanted* (#5760, pure)."""
    if case.remediation_kind != "patch" or not wanted:
        return False
    return any(case_keys.canonical_key(k) in wanted for k in case.keys or [] if k.startswith("patch:vulnerability/"))


def _found_on(signal: Any) -> str:
    evidence = getattr(signal, "evidence", None)
    return str(evidence.get("found_on_case") or "").strip() if isinstance(evidence, dict) else ""


async def covering_case(db: AsyncSession, signal: CtemSignal, *, vertical: str = "cyber") -> CtemCase | None:
    """The open case that already covers *signal*'s fix, ``None`` when none does (#4840, #5760).

    An upgrade case holds the fix's key, one of its aliases, or a key of its family (the same package
    in the same repository, #3197), and its target ``fixed_version`` is at or above the version the
    signal needs: upgrading to the case's target fixes the signal too. A version that cannot be
    compared never matches (doubt opens nothing).

    #5760: a patch case keyed ``patch:vulnerability/<cve>`` covers any signal naming that CVE (its
    fix key or its CVEs), whatever ``fixed_version`` holds: a CVE case is one remediation for every
    device it names. The case a side finding was found on (``evidence.found_on_case``) wins when it
    is such a case. Reads only; the caller joins.
    """
    cases = await ctem_open_cases.read_open_cases(db, signal.organization_id, vertical)
    cve_keys = cve_case_keys(signal)
    if cve_keys:
        found_on = _found_on(signal)
        # #7356: the case of another update of the CVE, on another product line, does not cover it.
        named = named_updates.named_update(fix_resolution.fix_of(signal))
        covering = [
            c
            for c in cases
            if _covers_cve(c, cve_keys) and not (named and named_updates.works_another_update(c, named.fix))
        ]
        for case in covering:
            if found_on and str(case.id) == found_on:
                return case
        if covering:
            return covering[0]
    fix = fix_resolution.fix_of(signal)
    if fix.kind != "upgrade" or not fix.fixed_version:
        return None

    wanted = {fix.key, case_keys.canonical_key(fix.key), *fix.aliases}
    for case in cases:
        if case.remediation_kind != "upgrade" or not case.fixed_version:
            continue
        keys = case.keys or []
        same = any(k in wanted or case_keys.canonical_key(k) in wanted for k in keys)
        if not same and not (fix.family and any(k.startswith(fix.family) for k in keys)):
            continue
        if fixed_version.compare_versions(fix.fixed_version, case.fixed_version) in (-1, 0):
            return case
    return None


async def join_held_signal(
    db: AsyncSession,
    signal: CtemSignal,
    *,
    vertical: str = "cyber",
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
) -> CtemCase | None:
    """Join a signal the gate held on an admission threshold to the open case covering its fix (#4840).

    A signal held only on ``score_missing``, ``score_below_policy`` or ``dev_dependency`` whose fix an
    open upgrade case, or an open CVE patch case (#5760), already covers (:func:`covering_case`) is
    the same remediation: it joins that case (its CVE then shows among the case's CVEs through the
    signal row) instead of the watchlist, and its decision says so. Joining a CVE case, the signal
    records the CVE scores the case's members already hold (``case_scores``, #5760), so the case never
    reads "no score read" for a CVE it scored. Any other hold, a signal already in a case, no covering
    case, or case opening paused for *vertical* (#1951) leaves the signal as the gate decided it. The
    caller commits.
    """
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    held = decision.get("reason_code")
    # A gate row the caller built without a case link (a recheck or test stand-in) reads as not in a case.
    in_case = getattr(signal, "case_id", None) is not None
    if in_case or decision.get("outcome") != "watchlist" or held not in admission.ADMISSION_HOLD_CODES:
        return None

    if not await opening_pause.is_on(db, vertical):
        return None
    case = await covering_case(db, signal, vertical=vertical)
    if case is None or await upgrade_join_refused(db, signal, case):
        # #6328: a held signal whose assets do not run the upgrade case's product stays as the gate decided it.
        return None
    fix = fix_resolution.fix_of(signal)
    # #5935: a device accepted as a risk for this CVE or fix joins no covering case either: the held signal
    # stays on the watchlist, now on the acceptance, and the accepted case records the sighting.

    if (
        await accepted_sightings.hold_on_accepted(db, signal, fix, vertical=vertical, now=now or datetime.now(UTC))
        is not None
    ):
        return None
    cve_join = case.remediation_kind == "patch"
    # A CVE case keeps its own keys (#5760): a device's patch key would title nothing on it.
    if not cve_join and fix.key not in (case.keys or []) and not await ctem_open_cases.add_keys(db, case, fix.key):
        return None  # merged away or closed meanwhile: the signal stays held, the next pass joins it
    if not await ctem_open_cases.still_open(db, case):
        return None  # #7456: closed since it was found, the same
    held_key = (case.keys or [fix.key])[0]
    extra: dict[str, Any] = {}
    if cve_join and (scores := await case_relevance.case_scores(db, case)):
        extra["case_scores"] = scores
    signal.decision = {
        **decision,
        **extra,
        "outcome": "case",
        "state": "confirmed",
        "reason": f"joined open case {held_key}; admission thresholds not applied"[: case_events.COLUMN_MAX],
        "reason_code": admission.JOINED_OPEN_CASE_CODE,
        "reason_params": {"case_key": held_key[: case_events.COLUMN_MAX], "held_on": held},
    }
    at = now or datetime.now(UTC)
    if not await link_signal(db, signal, case, vertical=vertical, events=events, now=at, created=False):
        await flag_decisions_on_join(db, signal, case, events=events, now=at)
    return case


async def join_threat_hits(
    db: AsyncSession,
    signal: CtemSignal,
    *,
    vertical: str = "cyber",
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
) -> CtemCase | None:
    """Join PIR desk hits on a threat to that threat's open case, asset match or not (#5178).

    A ``pir-desk:hits:`` signal (``scope_gate.pir_desk_hits``) is evidence of the hunt on its
    threat: the accounts, IPs and hosts it names stay in its evidence and the signal joins the open
    case keyed on the threat's OpenCTI id (#4953), whatever the gate resolved. ``None`` when the
    signal is not such hits, is already in a case, was discarded (contradicted, excluded, disabled
    account), no open case holds its threat, or case opening is paused (#1951): hits alone never
    open a case. The caller commits.
    """
    if not scope_gate.pir_desk_hits(
        getattr(signal, "source_provider", ""), getattr(signal, "subject_kind", None), getattr(signal, "dedupe_key", "")
    ):
        return None
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    if getattr(signal, "case_id", None) is not None or decision.get("outcome") == "discarded":
        return None

    if not await opening_pause.is_on(db, vertical):
        return None
    fix = fix_resolution.fix_of(signal)
    if not fix.key.startswith(f"{fix.kind}:threat/opencti:"):
        return None
    await ctem_open_cases.hold_key_lock(db, signal.organization_id, vertical, fix.key)
    case = await ctem_open_cases.open_case_for_key(db, signal.organization_id, vertical, fix.key, fix.aliases)
    if case is None or not await ctem_open_cases.still_open(db, case):  # #7456: closed since it was found
        return None
    held_key = fix.key if fix.key in (case.keys or []) else (case.keys or [fix.key])[0]
    signal.decision = {
        **decision,
        "outcome": "case",
        "state": "confirmed",
        "reason": f"joined open case {held_key}: PIR desk hits join their threat's case, asset match not required"[
            : case_events.COLUMN_MAX
        ],
        "reason_code": admission.JOINED_OPEN_CASE_CODE,
        "reason_params": {
            "case_key": held_key[: case_events.COLUMN_MAX],
            "held_on": str(decision.get("reason_code") or ""),
        },
    }
    at = now or datetime.now(UTC)
    if not await link_signal(db, signal, case, vertical=vertical, events=events, now=at, created=False):
        await flag_decisions_on_join(db, signal, case, events=events, now=at)
    return case


async def flag_decisions_on_join(
    db: AsyncSession,
    signal: CtemSignal,
    case: CtemCase,
    *,
    events: pending_events.PendingEvents | None = None,
    now: datetime,
    urgency_moved: bool = False,
) -> list[Any]:
    """Flag the open decisions of *case* a joining *signal* outdates (#5169); the flagged items.

    A signal joining a case that waits on a person changes the facts its open
    ``ctem:`` decisions were asked on: each gets a stamped note naming the signal
    and ``stale_evidence`` in its payload, as a retarget flags them (#3484), so
    the case page shows it and a close answered on it is not applied. #6580: a join
    that flags one asks the loop to run at once, one ask per burst of joins, raised
    after the commit whether or not the caller publishes *events*; the callers skip
    a signal that folded into a member, which brings no new fact.

    #7328: nor does a signal that repeats what the members already say (:mod:`join_facts`): it is on the case and in
    its history, and the decisions stand. *urgency_moved*: the join raised the severity or moved the deadline, a new
    fact whatever the signal says.
    """
    if case.state not in stale_decisions.FLAGGED_STATES:
        return []
    if not urgency_moved and not await join_facts.brings_new_fact(db, signal, case):
        return []
    flagged = await stale_decisions.flag_on_join(db, case, signal_id=str(signal.id), now=now)
    if flagged:
        await stale_decisions.request_recheck(db, case, events, signals=[str(signal.id)], decisions=flagged, now=now)
    return flagged


async def link_signal(
    db: AsyncSession,
    signal: CtemSignal,
    case: CtemCase,
    *,
    vertical: str,
    events: pending_events.PendingEvents | None,
    now: datetime,
    created: bool,
    by: person_choice.PersonChoice | None = None,
) -> bool:
    """Attach *signal* to *case*; whether it folded into an open member. One ``signal`` member and one history row, unless an open member has its identity.

    #6301: one case issue per CVE x asset. A joining signal whose source, CVEs and assets an open member
    of the case already has folds into that member as a sighting (``ctem_case_issue_fold``): no new issue
    row, no new "A signal joined the case" row; the signal is still linked to the case. #6580: a finding
    known by its GHSA id alone folds on its advisory identity. *by* (#7337): the person who added the signal and
    their reason go on the history row, also when it folds or its member opens again.
    """
    who = by.user_id if by is not None else SYSTEM_ACTOR
    # #7277: the signal joins again the case where a rollback closed its member: the same row opens again.
    own = await advisory_members.member_of(db, signal) if signal.case_id == case.id else None
    member = None if created or own is not None else await advisory_members.open_member_like(db, signal, case.id)
    if own is not None:
        own.open = True
        reason = by.reason if by is not None else "seen again after the rollback, confirmed by the scope gate"
        issue = f"{SIGNAL_SOURCE}:{own.external_id}"
        db.add(case_events.case_event(case.id, who, "issue_reopened", now, issue=issue, reason=reason))
    elif member is not None:
        advisory_members.fold_into_member(member, signal, now=now)
        if by is not None:
            issue = f"{SIGNAL_SOURCE}:{signal.id}"
            db.add(case_events.case_event(case.id, who, "signal", now, issue=issue, reason=by.reason))
    else:
        db.add(CtemCaseIssue(case_id=case.id, source=SIGNAL_SOURCE, external_id=str(signal.id), open=True))
        issue, why = f"{SIGNAL_SOURCE}:{signal.id}", by.reason if by is not None else None
        db.add(case_events.case_event(case.id, who, "signal", now, issue=issue, reason=why))
    signal.state = "case_opened"
    signal.case_id = case.id
    signal.updated_at = now
    if events is not None:
        events.verticals.add(vertical)
        events.frame(case, "created" if created else "signal", now)
    return member is not None
