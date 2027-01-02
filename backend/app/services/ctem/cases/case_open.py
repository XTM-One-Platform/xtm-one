# SPDX-License-Identifier: Apache-2.0

"""Opening a case from a signal, or joining an open one."""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, REMEDIATION_KINDS, CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import case_versions, fixed_version, product_keys, signal_assets
from app.services.ctem.cases import (
    case_cves,
    case_drift_declared,
    case_due,
    case_severity,
    case_title_count,
    case_topics,
    close_cancel,
    coverage_case,
    coverage_cases,
    crypto_severity,
    decision_due,
    decision_recheck,
    family_titles,
    first_measurement,
    opening_budget,
    product_labels,
    silence_ended,
    stale_computers,
    sweep_pace,
)
from app.services.ctem.cases import case_fixes as ctem_case_fixes
from app.services.ctem.cases import case_owner as ctem_case_owner
from app.services.ctem.cases import cases as rules
from app.services.ctem.core import clock
from app.services.ctem.core.folded_text import fold
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import (
    acceptance_cover,
    accepted_sightings,
    case_fix,
    case_history,
    case_join,
    control_signals,
    decided_hold,
    finding_families,
    fix_resolution,
    named_updates,
    opening_pause,
    pending_events,
    person_choice,
    resolved_sighting,
    same_upgrade,
    scope_gate,
    scoped_join,
    settled_relevance,
)
from app.services.ctem.scoping import join_keys as ctem_join_keys
from app.services.ctem.scoping import open_cases as ctem_open_cases
from app.services.ctem.signals.rollback import member_closed_by_rollback, waits_for_case

logger = logging.getLogger(__name__)


#: The remediation kinds a case opens with a validation plan whatever its path: closed only on a passing retest.
RETEST_REMEDIATIONS: tuple[str, ...] = (finding_families.MIGRATE_CRYPTOGRAPHY,)


#: Why a software signal with nothing to install opens no upgrade case (#2047).
NOTHING_TO_UPGRADE = (
    "no CVE, no affected version range and no fixed version: nothing to install (a vendor fix made "
    "service-side); kept to validate, no upgrade case"
)


#: Evidence keys any one of which names something an upgrade can act on.
_UPGRADE_FACTS: tuple[str, ...] = (
    "cve",
    "cve_id",
    "cves",
    "vulnerable_range",
    "affected_versions",
    "affected_packages",
    "fixed_version",
    "patched_versions",
)


def nothing_to_upgrade(signal: CtemSignal, fix: case_fix.CaseFix) -> bool:
    """Whether *fix* is an ``@latest`` upgrade the signal gives nothing to act on (pure, #2047).

    True only for an ``upgrade:...@latest`` key from a signal that names no CVE (subject or evidence),
    no affected range and no fixed version. A signal with any of them keeps its upgrade case.
    """
    if fix.kind != "upgrade" or not fix.key.endswith("@latest") or fix.fixed_version:
        return False
    for ref in (signal.subject_ref, signal.subject_label):
        if str(ref or "").strip().upper().startswith("CVE-"):
            return False
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    return not any(evidence.get(k) for k in _UPGRADE_FACTS)


def _remember_open_case(case: CtemCase) -> None:
    """#6221: a case opened inside a pass joins the open cases the pass holds for its organization."""
    held = ctem_open_cases.PASS_OPEN_CASES.get()
    if held is None:
        return
    rows = held.get((case.organization_id, case.vertical))
    if rows is not None and all(row is not case for row in rows):
        rows.append(case)


async def _open_case_for_family(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    fix: case_fix.CaseFix,
    *,
    now: datetime,
    events: pending_events.PendingEvents | None = None,
) -> CtemCase | None:
    """The open upgrade case of *fix*'s repository and package under another fixed version, joined (#3197).

    Two dependency alerts on one package of one repository that name different patched
    versions are one fix: upgrading to the higher version fixes both. The case keeps every
    key it receives, and its ``fixed_version`` and title move to the highest comparable
    version (never lowered; a version that cannot be compared leaves them as they are).
    ``None`` when *fix* has no family or no open case holds a key of it. A retarget that flags open
    decisions queues ``ctem_case.retargeted`` on *events* (#3882).
    """
    if not fix.family:
        return None

    # The oldest open case of the family is joined, so duplicates opened before #3197 resolve the same way on every pass.
    candidates = sorted(
        await ctem_open_cases.read_open_cases(db, organization_id, vertical),
        key=lambda c: clock.as_utc(getattr(c, "created_at", None)) or datetime.max.replace(tzinfo=UTC),
    )
    for case in candidates:
        if case.remediation_kind != "upgrade" or not any(k.startswith(fix.family) for k in case.keys or []):
            continue
        if fix.key not in (case.keys or []) and not await ctem_open_cases.add_keys(db, case, fix.key):
            return await _open_case_for_family(db, organization_id, vertical, fix, now=now, events=events)
        held, offered = case.fixed_version or "", fix.fixed_version or ""
        higher = fixed_version.compare_versions(offered, held)
        if higher is None:
            # Only a readable version replaces an unreadable one; an unreadable offer never moves the target.
            higher = (
                1
                if fixed_version.parse_version(offered) is not None and fixed_version.parse_version(held) is None
                else 0
            )
        if higher > 0:
            case.fixed_version = offered
            case.title = fix.title
            db.add(
                case_events.case_event(
                    case.id,
                    SYSTEM_ACTOR,
                    "retargeted",
                    now,
                    from_value=held[: case_events.COLUMN_MAX] or None,
                    to_value=fix.key[: case_events.COLUMN_MAX],
                    reason="a higher fixed version of the same package in the same repository (#3197)",
                )
            )
            # Its open decisions were filed for the old target: each says so and is marked stale (#3484).

            flagged = await decision_recheck.flag_open_decisions(db, case, old=held or None, new=offered, now=now)
            # The flag asks for a refile; the event starts the run that does it (#3882).
            case_topics.queue_retargeted(events, case, old=held or None, new=offered, flagged=flagged)
        return case
    return None


def _case_products(case: Any) -> set[str]:
    """The folded product names an upgrade case stands for: its label, and each upgrade key's product (#2700)."""
    names = {fold(getattr(case, "product_label", None))}
    for key in case.keys or []:
        parts = same_upgrade.upgrade_key_parts(key)
        if parts is not None:
            vendor, product, _version = parts
            names.add(product)
            if vendor != "-" and not product.startswith(vendor + " "):
                names.add(f"{vendor} {product}")
    return {n for n in names if n}


def _same_product(left: str, right: str) -> bool:
    """Whether two folded product names name one product, one behind its publisher (``chrome``, ``google chrome``)."""
    return left == right or left in product_keys.product_keys(right) or right in product_keys.product_keys(left)


async def _exposure_case(db: AsyncSession, signal: CtemSignal, vertical: str) -> CtemCase | None:
    """The open case that already holds the exposure a manual signal reports, else ``None`` (#2700).

    A patch case of the signal's CVE holds it; so does an upgrade case of one of the signal's
    products (the version it upgrades to set aside) whose running assets include every asset the
    signal names. A signal that names no CVE and no product, or an asset no such case runs on,
    finds none and opens its own case, as before.
    """
    cve, products, assets = ctem_join_keys.signal_exposure(signal)
    if not cve and not products:
        return None
    rows = await ctem_open_cases.read_open_cases(db, signal.organization_id, vertical)
    if cve:
        patch = f"patch:vulnerability/{cve.lower()}"
        for case in rows:
            if any(case_keys.canonical_key(k) == patch for k in case.keys or []):
                return case
    if not products:
        return None
    wanted = set(assets) | set(signal_assets.asset_names(signal))
    for case in rows:
        if case.remediation_kind != "upgrade":
            continue
        held = _case_products(case)
        if not any(_same_product(p, h) for p in products for h in held):
            continue
        if wanted and not wanted <= {fold(n) for n in await case_versions.running_asset_names(db, case)}:
            continue
        return case
    return None


#: #6328: why a signal did not join the upgrade case of its fix: none of its assets runs the case's product.
UPGRADE_ASSET_NOT_RUNNING_CODE = "upgrade_asset_not_running_product"


def park_not_running(signal: Any, case: Any) -> None:
    """Keep *signal* out of the upgrade *case* none of its assets runs, to validate with the reason (#6328)."""
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    held_key = str((getattr(case, "keys", None) or [""])[0])[: case_events.COLUMN_MAX]
    signal.state = "to_validate"
    signal.decision = {
        **decision,
        "outcome": "review",
        "state": "to_validate",
        "reason": f"none of the signal's assets runs the product of the open upgrade case {held_key}"[
            : case_events.COLUMN_MAX
        ],
        "reason_code": UPGRADE_ASSET_NOT_RUNNING_CODE,
        "reason_params": {"case_key": held_key, "case_id": str(getattr(case, "id", "") or "")},
    }


async def open_from_signal(
    db: AsyncSession,
    signal: CtemSignal,
    *,
    vertical: str = "cyber",
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
    by: person_choice.PersonChoice | None = None,
    ended: silence_ended.Ended | None = None,
) -> CtemCase | None:
    """Open (or join) the case of a confirmed, in-scope signal; ``None`` when the signal opens none.

    While an administrator paused case opening for *vertical* (#1951) it opens and joins nothing:
    the signal stays confirmed with ``case_id`` null. The switch is read here, fresh, whatever the
    caller checked before (#2536): the single choke point no automatic path can pass.

    A signal that already names a case opens none, unless a rollback closed its member there (#7277): it joins that
    case again while another member keeps it open, and leaves it for a new one once it is closed.

    *by* (#7337): a person opens the case. Their choice wins over what holds a sighting back on a judgement: a
    declared drift, a silent sensor that sent data again, nothing to upgrade, a fix already resolved, settled or
    decided, the opening budget. A pause, an accepted risk and assets that do not run the case's product still open
    nothing: ``by.refused`` says which.

    *ended* (#7436): the silent-sensor signals a pass already knows are over (:func:`silence_ended.ended`).

    The caller commits, then calls :func:`publish_pending` with *events*.
    """
    decision = signal.decision or {}
    if signal.state != "confirmed" or decision.get("outcome") != "case":
        return None
    if signal.case_id is not None and not await db.scalar(
        select(member_closed_by_rollback()).where(CtemSignal.id == signal.id)
    ):
        return None
    if not await opening_pause.is_on(db, vertical):
        if by is not None:
            by.refused = person_choice.PAUSED
        return None
    now = now or datetime.now(UTC)
    # #4026: a drift on a host the inventory declares by now opens no case; the signal is discarded.

    if by is None and await case_drift_declared.drop_if_declared(db, signal, now=now):
        return None
    if by is None and await silence_ended.opens_nothing(db, signal, now=now, known=ended):
        return None
    fix = fix_resolution.fix_of(signal)
    if by is None and nothing_to_upgrade(signal, fix):
        # #2047: no CVE, no affected range, no fixed version: a vendor fix made service-side leaves nothing to
        # install, so no upgrade case opens; the signal is kept and parked for a person to validate.
        signal.state = "to_validate"
        signal.decision = {**decision, "outcome": "review", "state": "to_validate", "reason": NOTHING_TO_UPGRADE}
        return None
    severity, hours, scenarios = case_severity.severity_of(decision)
    if fix.key.startswith("migrate_cryptography:pqc_readiness/"):
        # #3939: a readiness case is high on a classical-only key exchange or TLS below 1.2, medium on certificate debt.
        severity = crypto_severity.case_severity(signal.evidence, severity)
    # #2558: the lookup and the insert under the key's lock, so two openings of one fix meet.
    if fix.family:
        # #3197: two fixed versions of one package in one repository meet on the family's lock first.
        await ctem_open_cases.hold_key_lock(db, signal.organization_id, vertical, fix.family)
    # #7356: a signal that names a flaw and its update meets an opening on either.
    for key in sorted({fix.key, *fix.extra_keys}):
        await ctem_open_cases.hold_key_lock(db, signal.organization_id, vertical, key)
    # #7440: two records of one silent computer meet on the computer, whatever name each gives it.
    computer = await stale_computers.computer_of(db, signal)
    for key in computer.lock_keys if computer is not None else ():
        await ctem_open_cases.hold_key_lock(db, signal.organization_id, vertical, key)
    # #6221: the lookup that decides between joining and opening reads the open cases fresh, under the key lock,
    # never the per-pass read of :func:`open_cases_per_pass`: a case another worker opened since must be joined.
    ctem_open_cases.forget_open_cases(signal.organization_id, vertical)
    # #5935: a device a person accepted as a risk for this CVE or fix joins no case while the acceptance
    # holds: the sighting goes on the accepted case, so no open case counts it and no card names it again. A signal
    # that names a device no acceptance covers goes on (#6703).

    if await accepted_sightings.hold_on_accepted(db, signal, fix, vertical=vertical, now=now) is not None:
        if by is not None:
            by.refused = person_choice.ACCEPTED_RISK
        return None
    case = await ctem_open_cases.locked_case(db, signal.case_id) if signal.case_id is not None else None
    if case is not None and case.state not in OPEN_STATES:
        signal.case_id = case = None
    while case is None or case.id != signal.case_id:
        if computer is not None:
            case = await stale_computers.open_case(
                db, computer, organization_id=signal.organization_id, vertical=vertical, key=fix.key
            )
            break
        case, extra = await named_updates.open_case(db, signal.organization_id, vertical, fix)
        if case is not None and await case_join.upgrade_join_refused(db, signal, case):
            # #6328: an upgrade case is joined only by a signal whose assets run its product.
            park_not_running(signal, case)
            if by is not None:
                by.refused = person_choice.NOT_RUNNING
            return None
        # #5572: the fix a single-CVE device signal names stays on its case, so the next CVE of that fix joins it.
        # #7243: added before the join writes anything, so a case merged away or closed meanwhile is looked up again.
        if case is None or not extra or await ctem_open_cases.add_keys(db, case, *extra):
            break
    if case is None and fix.family:
        case = await _open_case_for_family(db, signal.organization_id, vertical, fix, now=now, events=events)
    if case is None and by is None and hold_unjoined_hits(signal):
        # #5178: PIR desk hits join their threat's open case; they never open one of their own.
        return None
    if case is None and fix.kind == "manual":
        # #2700: an exposure an open patch or upgrade case already holds joins that case, its key added there.
        case = await _exposure_case(db, signal, vertical)
        while (
            case is not None
            and fix.key not in (case.keys or [])
            and not await ctem_open_cases.add_keys(db, case, fix.key)
        ):
            case = await _exposure_case(db, signal, vertical)
    if case is None and scoped_join.scoped_path(signal):
        # #6400: a blind spot or control decay keyed on its device alone, whose primary asset or asset group an open
        # restore_control or restore_coverage case already works, joins that case (no case opens, no Loop run). A key
        # match came first; a signal whose key names its cause, control or fix goes to that fix's case (#6828).
        held = await ctem_open_cases.read_open_cases(db, signal.organization_id, vertical)
        case = await scoped_join.scoped_case(db, signal, held)
    past: list[str] = []
    if case is None and by is None:
        # #5618: a passive sighting with no new fact on the key of a resolved case opens nothing: watchlist,
        # the sighting recorded on the resolved case, no gate and no SLA.
        keys = await named_updates.closed_keys(db, signal, fix, vertical)
        if await resolved_sighting.hold_on_resolved(db, signal, vertical=vertical, keys=keys, now=now) is not None:
            return None
        # #7440: a silent computer nobody saw active since its case closed opens nothing. Its case answers for it,
        # never the relevance settled on its name, which another computer may bear.
        if computer is not None:
            if await stale_computers.hold_same_silence(db, signal, computer, vertical=vertical, now=now) is not None:
                return None
        # #5902: a signal with no new fact on a key scoping settled below the relevance bar (newest resolved
        # case not_relevant with a not-relevant record) opens nothing either, active or passive. A device signal
        # naming several CVEs is held only when each of them is settled (#6438).

        elif (
            await settled_relevance.hold_on_settled(db, signal, vertical=vertical, keys=keys, now=now, notes=past)
            is not None
        ):
            return None
        # #5961: a signal with no new fact (no KEV, PIR, proof, score rise or new fixed version) on a key whose
        # newest resolved case a person closed by decision opens nothing either, active or passive, while it names
        # only the devices decided (#6703).

        if (
            await decided_hold.hold_on_decided(db, signal, vertical=vertical, keys=keys, now=now, notes=past)
            is not None
        ):
            return None
    if case is None and by is None and not await opening_budget.take_opening_token(vertical):
        # #2570: the per-minute opening budget of the vertical is spent: the signal stays confirmed
        # with no case and opens on a next pass (the paced pass of the autonomous tick, the sweep).
        return None
    if case is not None and not await ctem_open_cases.still_open(db, case):
        # #7456: closed since it was found: the signal stays confirmed with no case, as above, and a next pass opens
        # or reopens one for it. It never joins a case that closed before anyone saw it.
        return None
    created = case is None
    urgency: tuple[str | None, datetime | None] | None = None
    if case is None:
        held = await ctem_open_cases.read_open_cases(db, signal.organization_id, vertical) if fix.extra_keys else []
        keys, title = named_updates.opening_fix(fix, held, signal)
        case = CtemCase(
            id=uuid.uuid4(),
            organization_id=signal.organization_id,
            vertical=vertical,
            title=title,
            remediation_kind=fix.kind if fix.kind in REMEDIATION_KINDS else "manual",
            keys=list(keys),
            pinned_issues=[],
            state="new",
            state_since=now,
            # #7319: the case of the silent sensors is a coverage case, whichever path opened it.
            trigger_path="blind_spot" if fix.key == case_keys.SILENT_SENSOR_KEY else signal.trigger_path,
            risk_scenario_ids=scenarios,
            severity=severity,
            sla_due_at=now + timedelta(hours=hours) if hours else None,
            due_at=now + timedelta(hours=hours) if hours else None,
            tickets=[],
            validations=[],
            validation_plan=signal.trigger_path in ("proven_exploitable", "mitigation_regression")
            or fix.kind in RETEST_REMEDIATIONS,
            fixed_version=fix.fixed_version,
            fixed_versions=dict(fix.fixed_versions),
            # #4331: a patch case whose fix map names several products names them all.
            product_label=product_labels.products_label(fix.fixed_versions, product_labels.product_label(signal))
            if fix.kind == "patch"
            else product_labels.product_label(signal),
            created_at=now,
        )
        db.add(case)
        await db.flush()
        _remember_open_case(case)
        db.add(
            case_events.case_event(
                case.id,
                by.user_id if by is not None else SYSTEM_ACTOR,
                "created",
                now,
                to_value=keys[0],
                reason=by.reason if by is not None else f"signal {signal.id}",
            )
        )
        # #7583: a closed case of its key did not cover this finding: the person who reads both is told why.
        for why in dict.fromkeys(past):
            db.add(case_events.case_event(case.id, SYSTEM_ACTOR, "note", now, reason=f"Opened as new: {why}"))
        # #2560: the majority asset group's owner, else a primary asset's, the default, the CTEM decider;
        # never the device user. The reason and the contributors go on the owner event.

        route = await ctem_case_owner.route_for_signal(db, signal, case)
        if not route.empty:
            # One owner (#5271): a person, or a platform group owning the case as a team (#2577), never both.
            case.owner_user_id = route.owner
            case.owner_group_id = route.team_id
            db.add(ctem_case_owner.owner_event(case.id, route, now=now, actor=SYSTEM_ACTOR))
        elif by is not None:
            # #7337: with nobody to route it to, the case belongs to the person who opened it.
            case.owner_user_id = uuid.UUID(by.user_id)
            db.add(case_events.case_event(case.id, by.user_id, "owner", now, to_value=by.user_id))
    else:
        # A second signal on the same fix: the most urgent severity and the earliest SLA win.
        urgency = case_due.urgency_of(case)
        if severity and (
            case.severity is None
            or case_severity.SEVERITY_RANK[severity] < case_severity.SEVERITY_RANK.get(case.severity, 9)
        ):
            case.severity = severity
        if hours:
            due = now + timedelta(hours=hours)
            current = clock.as_utc(case.sla_due_at)
            if current is None or current > due:
                case_due.move_sla(case, due)
        if (moved := case_due.moved_event(case, urgency, now)) is not None:
            db.add(moved)
        case.risk_scenario_ids = sorted(set(case.risk_scenario_ids or []) | set(scenarios))
        if not case.product_label:  # #2755: a case opened without its product takes the one a joining signal names
            case.product_label = product_labels.product_label(signal)
        elif (weighted := case_cves.cve_evidence_product(signal)) and product_labels.replaces_label(case, weighted):
            # #3949: a label set from one unverified relation gives way to the product the CVE's evidence
            # resolved in inventory, so the label, the title and the fix map name one product.
            case.product_label = weighted[:200]
        # #2883: the per-product fixes a joining CVE signal names; an upgrade case keeps its per-platform map.
        if case.remediation_kind != "upgrade" and not case.fixed_versions and fix.fixed_versions:
            case.fixed_versions = dict(fix.fixed_versions)
            case.fixed_version = case.fixed_version or fix.fixed_version
        elif case.remediation_kind == "patch" and case.fixed_versions and fix.fixed_versions:
            # #3954: a joining signal naming more release lines widens the case's fixes, one per line;
            # #4331: a product it names that the case lacks is added with its own fix.
            merged = ctem_case_fixes.merged_product_fixes(case.fixed_versions, fix.fixed_versions)
            if merged != dict(case.fixed_versions):
                case.fixed_versions = merged
                if not ctem_case_fixes.shares_one_fix(merged):
                    case.fixed_version = None
                case.product_label = product_labels.products_label(merged, case.product_label)
    folded = await case_join.link_signal(
        db, signal, case, vertical=vertical, events=events, now=now, created=created, by=by
    )
    urgency_moved = urgency is not None and urgency != case_due.urgency_of(case)
    if not created and not folded:
        await case_join.flag_decisions_on_join(db, signal, case, events=events, now=now, urgency_moved=urgency_moved)
    if urgency_moved:
        await decision_due.follow_case(db, case, now=now)
    if not created and fix.key.startswith(control_signals.FIRST_MEASUREMENT_PREFIX):
        # #3202: the roll-up title counts the assets the joining signal adds.
        await first_measurement.retitle_first_measurement(db, case)
    elif not created and family_titles.is_finding_family_key(fix.key):
        # #4557: a weakness family case counts the hosts the joining signal adds.
        await family_titles.retitle_finding_family(db, case)
    elif not created and coverage_case.cause_of_key(case.keys or []) is None:
        # #5640: a CVE patch case names its CVEs and the device count the joining signal adds.
        # #6683: any other title that ends with a device count follows it.
        await case_title_count.follow_devices(db, case, now=now)
    if not created:
        # #5587, #6497: a cause roll-up counts its devices; a newer reading of one replaces the earlier member.
        # #6682: a signal of another kind that joins it changes the count and the words too.
        await coverage_cases.settle_coverage_case(db, case, now=now)
    if created and computer is not None:
        await stale_computers.note_possible_duplicates(db, case, computer, now=now)
    if created and by is None and await _resolved_on_inventory(db, case, events=events, now=now):
        return case
    if created and events is not None:
        events.add(
            case_topics.CASE_OPENED,
            case_topics.opened_data(case),
            pending_events.event_id_of(case_topics.CASE_OPENED, case, "open"),
        )
    return case


async def _resolved_on_inventory(
    db: AsyncSession, case: CtemCase, *, events: pending_events.PendingEvents | None, now: datetime
) -> bool:
    """Resolve a new upgrade case the inventory already shows fixed on every asset, before the loop starts.

    The installed versions are read when the case opens, not after the review: a
    case whose every asset runs the fixed version or later is not affected, so it
    closes on that deterministic check (``fixed``, with the inventory as evidence)
    and raises ``ctem_case.resolved`` instead of ``ctem_case.opened``. No threat
    package is drafted and no gate reaches a person. An unknown or uncomparable
    version, a platform without its fix, or a case that needs its validation
    proof keeps the case open (doubt moves forward, #1606).
    """
    if case.remediation_kind != "upgrade" or not case.fixed_version or case.validation_plan:
        return False

    running = await case_versions.for_case(db, case)
    if not case_versions.all_on_fixed(running):
        return False
    assets = int((running or {}).get("assets_on_fixed") or 0)
    evidence = f"{rules.FIXED_IN_INVENTORY}: {assets} asset(s) on {case.fixed_version} or later"
    db.add(case_history.transition(case, "resolved", now, reason="not affected at opening", evidence=evidence[:500]))
    case.resolution_kind = "fixed"

    # A case closed by the loop waits on nobody (#3337); a case resolved at opening rarely has any work yet.
    await close_cancel.cancel_on_close(db, case, state="resolved", actor=SYSTEM_ACTOR, actor_kind="system", now=now)
    if events is not None:
        events.add(
            case_topics.CASE_RESOLVED,
            pending_events.case_data(case),
            pending_events.event_id_of(case_topics.CASE_RESOLVED, case, "open"),
        )
        events.frame(case, "state", now)
    return True


async def join_case(
    db: AsyncSession,
    signal: CtemSignal,
    case: CtemCase,
    *,
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
    ended: silence_ended.Ended | None = None,
) -> bool:
    """Join a confirmed, in-scope signal to the case that already holds its fix, whatever the case's state (#1529).

    A source reader's signal about an issue a case already groups joins that
    case instead of opening a second one; ``False`` when the signal opens no case,
    while case opening is paused for the case's vertical (#2536), when *case* is
    accepted as a risk for other flaws (#6726), and when it reports a silent sensor
    that sent data again (#7436, *ended* as in :func:`open_from_signal`).
    """
    decision = signal.decision or {}
    if signal.state != "confirmed" or decision.get("outcome") != "case" or signal.case_id is not None:
        return False

    if not await opening_pause.is_on(db, case.vertical):
        return False
    at = now or datetime.now(UTC)
    if await silence_ended.opens_nothing(db, signal, now=at, known=ended):
        return False
    # #6726: an accepted case takes no flaw its entry does not cover.
    if case.state == "accepted_risk" and not await acceptance_cover.takes(db, case, signal, now=at):
        return False
    if not await case_join.link_signal(db, signal, case, vertical=case.vertical, events=events, now=at, created=False):
        await case_join.flag_decisions_on_join(db, signal, case, events=events, now=at)
    return True


def hold_unjoined_hits(signal: CtemSignal) -> bool:
    """Keep PIR desk hits no open case of their threat holds out of a new case (#5178); whether it held them.

    Hits whose evidence resolved an asset are decided ``case`` by the gate; with no open case of
    their threat they would open one of their own. Hits alone never open a case: the signal waits
    ``to_validate`` with ``pir_desk_hits_no_case`` and joins once the threat's case is open.
    """
    if not scope_gate.pir_desk_hits(getattr(signal, "subject_kind", None), getattr(signal, "dedupe_key", "")):
        return False
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "to_validate"
    signal.decision = {
        **decision,
        "outcome": "to_validate",
        "state": "to_validate",
        "reason": "PIR desk hits on this threat: no open case of the threat to join; hits alone open no case",
        "reason_code": scope_gate.PIR_DESK_HITS_NO_CASE_CODE,
        "reason_params": {},
    }
    return True


async def open_waiting(
    db: AsyncSession,
    *,
    vertical: str,
    events: pending_events.PendingEvents | None,
    now: datetime,
    counts: dict[str, int],
    deadline: float | None = None,
) -> bool:
    """Open the cases of up to ``SWEEP_BATCH`` waiting confirmed signals, oldest sighting first; adds to *counts*.

    True when the pass stopped on the per-minute opening budget (#2570,
    ``opening_budget.take_opening_token``): the rest waits for the next pass.

    The caller checked :func:`ctem_case_opening.may_open_waiting` and commits. The switch is read
    again before every signal: an administrator who pauses case opening mid-pass stops the pass at
    the next signal, not after the batch (#2536).
    """
    waiting = (
        (
            await db.execute(
                select(CtemSignal)
                .where(waits_for_case())
                .order_by(CtemSignal.last_seen_at.asc())
                .limit(sweep_pace.SWEEP_BATCH)
            )
        )
        .scalars()
        .all()
    )
    ended: silence_ended.Ended | None = None
    for signal in waiting:
        if deadline is not None and time.monotonic() >= deadline:
            logger.info("CTEM case opening of %s: the pass reached its deadline; the rest of the batch waits", vertical)
            break
        if not await opening_pause.is_on(db, vertical):
            logger.info("CTEM case opening paused for %s mid-pass; the rest of the batch waits", vertical)
            break
        if await opening_budget.budget_left(vertical) == 0:
            logger.info("CTEM case opening of %s: the per-minute budget is spent; the rest waits", vertical)
            return True
        if ended is None:
            ended = await silence_ended.ended(db, waiting, now=now)
        before = len(events.items) if events is not None else 0
        frames_before = len(events.frames) if events is not None else 0
        # Read before the savepoint: its rollback expires the signal, and a lazy refresh on an
        # AsyncSession raises MissingGreenlet inside the handler, which would stop the whole pass.
        signal_id = signal.id
        # One savepoint per signal: a signal that cannot be opened is skipped, never the whole pass.
        try:
            async with db.begin_nested():
                case = await open_from_signal(db, signal, vertical=vertical, events=events, now=now, ended=ended)
        except Exception:
            if events is not None:
                del events.items[before:]
                del events.frames[frames_before:]
            counts["skipped"] += 1
            logger.warning("CTEM case not opened for signal %s; skipped this sweep", signal_id, exc_info=True)
            continue
        if case is None:
            continue
        opened = events is not None and len(events.items) > before
        counts["opened" if opened else "joined"] += 1
    return False
