# SPDX-License-Identifier: Apache-2.0

"""#6301: one case issue per CVE x asset, at the join and once over the stored cases.

A case groups its source issues as ``signal`` members (``ctem_case_issues``), one row per member signal,
each with a ``signal`` history row ("A signal joined the case"). Before this change a further signal
about a CVE the case already held on the same assets (a vendor listing one OpenCTI Software per hardware
SKU, a re-sighting under another key) added one more identical row and one more history row: 187 issue
rows and 561 history rows for one CVE on one production case.

The identity of a member is :func:`~app.services.ctem.scoping.advisory_members.member_identity`: its source, the CVEs it names and the inventory
assets its decision matched (``ctem_primary_assets.decision_assets``). Two members with one identity
are one issue of the case. #6688: a signal whose source names its device by id is compared by the inventory asset of
that id, never by a name two devices may share: the two records of one computer are one issue, two computers of one
name are two. An id the inventory does not hold is compared as it is: two issues rather than a guess.

- **At the join** (:func:`~app.services.ctem.scoping.advisory_members.open_member_like`, :func:`~app.services.ctem.scoping.advisory_members.fold_into_member`, called by
  ``case_join.link_signal``): a signal whose identity an open member of the case already has folds into
  that member as a sighting: the member's evidence merged (every product kept), its ``seen_count``
  summed and ``last_seen_at`` widened. The signal is linked to the case (``case_id``, ``case_opened``,
  ``decision.folded_into_member``) but adds no issue row and no history row. A signal that names no CVE
  is compared by its advisory (#6580, :func:`~app.services.ctem.scoping.advisory_members.advisory_identity`): the same GHSA id, package, installed
  version, repository, file **and** source entry (:data:`~app.services.ctem.scoping.advisory_members.SOURCE_ENTRY_EVIDENCE`: the source's own id of the
  scanned repository or branch). An entry that differs or is not known folds nothing: two branches of one
  repository are two findings. The boot repair below reads the CVE identity alone.
- **At a source close** (:func:`mark_source_state`, :func:`member_of`, :func:`open_at_source`, #6580): a
  member closes only once it and every signal folded into it closed at source.
- **Once over the stored cases** (:func:`repair_duplicate_members`, :func:`run_upgrade_repair`): per
  case, the members with one identity fold into the oldest (its row open when any of them was); the
  other rows go, with their ``signal``, ``issue_closed`` and ``issue_reopened`` history rows, and the
  kept ``signal`` history row says how many signals joined. The member signals stay linked to the case
  (they are its provenance), nothing a person wrote is touched, a pinned member is re-pointed to the
  kept one. Dry run by default; idempotent (a folded case has one row per identity).
- **Then the folds of two devices are undone** (:func:`split_devices`, #6688): on the open cases, a signal folded into
  the issue of another device gets its own, open or closed as its finding is.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String, cast, delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import case_signal_devices
from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
from app.services.ctem.cases import signal_joins
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import advisory_members

logger = logging.getLogger(__name__)

#: The history kinds about one member that go with a folded-away member.
MEMBER_EVENT_KINDS: tuple[str, ...] = ("signal", "issue_closed", "issue_reopened")
#: What the history of a case says of an issue :func:`split_devices` added.
SPLIT_REASON = "its own device, listed until now under another of the same name"
UPGRADE_REPAIR_VERSION = "6688a"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:case-issue-fold:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-case-issue-fold"
#: An attempt recorded for this long keeps a restarted worker from starting the scan again (#5703).
UPGRADE_ATTEMPT_KEY = f"ctem:case-issue-fold:{UPGRADE_REPAIR_VERSION}:attempt"
UPGRADE_RETRY_SECONDS = 6 * 3600


def mark_source_state(signal: CtemSignal, *, closed_at: datetime | None, state: str = "fixed") -> None:
    """Record on *signal* that its source closed it, or (``None``) reopened it (#6580).

    A reopening is stored as a null, not as an absent key: absent means never recorded (:func:`open_at_source`).
    #6858: *state* says what it became there; anything but ``fixed`` is kept (:func:`~app.services.ctem.risks.close_reasons.ended_unfixed`).
    """
    decision = dict(signal.decision) if isinstance(signal.decision, dict) else {}
    decision[CLOSED_AT_SOURCE] = closed_at.isoformat() if closed_at is not None else None
    decision.pop(close_reasons.ENDED_AS, None)
    if closed_at is not None and state != "fixed":
        decision[close_reasons.ENDED_AS] = state
    signal.decision = decision


async def case_ended_unfixed(db: AsyncSession, case_id: uuid.UUID) -> str:
    """``ignored`` or ``deleted`` when a source closed a signal of the case that way, else ``""`` (#6858)."""
    ended = CtemSignal.decision[close_reasons.ENDED_AS].astext
    found = await db.execute(select(ended).where(CtemSignal.case_id == case_id, ended.is_not(None)))
    states = set(found.scalars())
    return next((state for state in ("ignored", "deleted") if state in states), "")


async def _row_of(db: AsyncSession, case_id: uuid.UUID, external_id: str) -> CtemCaseIssue | None:
    return (
        await db.execute(
            select(CtemCaseIssue).where(
                CtemCaseIssue.case_id == case_id,
                CtemCaseIssue.source == close_reasons.SIGNAL_SOURCE,
                CtemCaseIssue.external_id == external_id,
            )
        )
    ).scalar_one_or_none()


async def member_of(db: AsyncSession, signal: CtemSignal) -> CtemCaseIssue | None:
    """The issue row that stands for *signal* on its case: its own, else the one it folded into (#6580).

    A signal the boot repair folded names no member: it is found by its CVE identity.
    """
    case_id = signal.case_id
    if case_id is None:
        return None
    row = await _row_of(db, case_id, str(signal.id))
    if row is not None:
        return row
    ref = (
        str((signal.decision or {}).get(advisory_members.FOLDED_INTO) or "")
        if isinstance(signal.decision, dict)
        else ""
    )
    if ref.startswith(f"{close_reasons.SIGNAL_SOURCE}:"):
        row = await _row_of(db, case_id, ref.partition(":")[2])
        if row is not None:
            return row
    identity = advisory_members.member_identity(signal)
    if identity is None:
        return None
    found = await db.execute(
        select(CtemCaseIssue, CtemSignal)
        .join(CtemSignal, advisory_members.member_join(case_id, open_only=False))
        .where(func.lower(CtemSignal.source_provider) == identity[0])
        .order_by(CtemSignal.first_seen_at, CtemSignal.id)
        .limit(advisory_members.MEMBER_SCAN_LIMIT)
    )
    rows = [
        (issue, other)
        for issue, other in found.all()
        if advisory_members.identities_match(advisory_members.member_identity(other), identity)
    ]
    if not rows:
        return None
    devices = await advisory_members.devices_of(
        db, signal.organization_id, [signal, *(other for _issue, other in rows)]
    )
    own = advisory_members.member_identity(signal, devices)
    return next((issue for issue, other in rows if advisory_members.member_identity(other, devices) == own), None)


async def open_at_source(db: AsyncSession, member: CtemCaseIssue) -> int:
    """How many signals standing behind *member* (its own and those folded into it) their source has not closed (#6580).

    A signal closed before the mark existed carries none: its exposure finding, fixed at source, answers for it.
    """
    rows = list(
        (
            await db.execute(
                select(CtemSignal)
                .outerjoin(CtemCaseIssue, advisory_members.member_join(member.case_id, open_only=False))
                .where(
                    CtemSignal.case_id == member.case_id,
                    (CtemCaseIssue.id.is_(None)) | (cast(CtemSignal.id, String) == member.external_id),
                )
            )
        ).scalars()
    )
    own = next((row for row in rows if str(row.id) == member.external_id), None)
    names = advisory_members.member_identity(own) if own is not None else None
    alike = [row for row in rows if advisory_members.identities_match(advisory_members.member_identity(row), names)]
    devices = await advisory_members.devices_of(db, own.organization_id, alike) if own is not None and alike else {}
    identity = advisory_members.member_identity(own, devices) if own is not None else None
    ref = f"{close_reasons.SIGNAL_SOURCE}:{member.external_id}"
    count = 0
    unrecorded: list[CtemSignal] = []
    for row in rows:
        decision = row.decision if isinstance(row.decision, dict) else {}
        same = (
            row is own
            or decision.get(advisory_members.FOLDED_INTO) == ref
            or (identity and advisory_members.member_identity(row, devices) == identity)
        )
        if not same or decision.get(CLOSED_AT_SOURCE):
            continue
        count += 1
        if CLOSED_AT_SOURCE not in decision:
            unrecorded.append(row)
    return count - await _ended_findings(db, unrecorded) if unrecorded else count


async def _ended_findings(db: AsyncSession, signals: list[CtemSignal]) -> int:
    """How many of *signals* (one organization) have an exposure finding at source, none of them open."""
    from app.models.exposure_finding import ExposureFinding
    from app.services.exposure_findings import of_signals

    pairs = [((s.source_provider or "").lower(), s.source_external_id or "") for s in signals]
    wanted = [pair for pair in pairs if all(pair)]
    if not wanted:
        return 0
    found = await db.execute(
        select(
            func.lower(ExposureFinding.source_provider),
            ExposureFinding.external_id,
            ExposureFinding.state,
            ExposureFinding.other_issues,
        ).where(ExposureFinding.organization_id == signals[0].organization_id, *of_signals(wanted))
    )
    states: dict[tuple[str, str], set[str]] = {}
    for provider, external_id, state, others in found.all():
        for issue_id in (external_id, *(others or ())):
            states.setdefault((str(provider), str(issue_id)), set()).add(str(state))
    return sum(pair in states and "open" not in states[pair] for pair in pairs)


async def _counts(db: AsyncSession, organization_id: uuid.UUID) -> tuple[int, int]:
    """``(signal members, signal history rows)`` over the organization's cases."""
    members = await db.scalar(
        select(func.count(CtemCaseIssue.id))
        .join(CtemCase, CtemCase.id == CtemCaseIssue.case_id)
        .where(CtemCase.organization_id == organization_id, CtemCaseIssue.source == close_reasons.SIGNAL_SOURCE)
    )
    events = await db.scalar(
        select(func.count(CtemCaseEvent.id))
        .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
        .where(CtemCase.organization_id == organization_id, CtemCaseEvent.kind == "signal")
    )
    return int(members or 0), int(events or 0)


async def repair_duplicate_members(
    db: AsyncSession, organization_id: uuid.UUID, *, dry_run: bool = True
) -> dict[str, Any]:
    """Fold the members of one identity of every case of *organization_id* into one; dry run unless told.

    Answers ``cases`` (cases with a fold), ``members_removed``, ``events_removed`` and the
    ``members_before`` / ``members_after`` and ``signal_events_before`` / ``signal_events_after`` counts.
    The caller commits.
    """
    members_before, events_before = await _counts(db, organization_id)
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "cases": 0,
        "members_removed": 0,
        "events_removed": 0,
        "members_before": members_before,
        "signal_events_before": events_before,
    }
    crowded = list(
        (
            await db.execute(
                select(CtemCaseIssue.case_id)
                .join(CtemCase, CtemCase.id == CtemCaseIssue.case_id)
                .where(CtemCase.organization_id == organization_id, CtemCaseIssue.source == close_reasons.SIGNAL_SOURCE)
                .group_by(CtemCaseIssue.case_id)
                .having(func.count(CtemCaseIssue.id) > 1)
            )
        ).scalars()
    )
    for case_id in sorted(crowded, key=str):
        found = (
            await db.execute(
                select(CtemCaseIssue, CtemSignal)
                .join(CtemSignal, advisory_members.member_join(case_id, open_only=False))
                .where(CtemSignal.organization_id == organization_id)
            )
        ).all()
        groups: dict[tuple[Any, ...], list[tuple[CtemCaseIssue, CtemSignal]]] = defaultdict(list)
        devices = await advisory_members.devices_of(db, organization_id, (signal for _issue, signal in found))
        for issue, signal in found:
            identity = advisory_members.member_identity(signal, devices)
            if identity is not None:
                groups[(*identity, advisory_members.unmatched_devices(signal))].append((issue, signal))
        removed: list[tuple[CtemCaseIssue, CtemSignal, int]] = []
        for group in groups.values():
            if len(group) < 2:
                continue
            group.sort(key=lambda pair: (pair[1].first_seen_at or datetime.min.replace(tzinfo=UTC), str(pair[1].id)))
            kept_issue, kept_signal = group[0]
            if not dry_run and not kept_issue.open and any(issue.open for issue, _ in group):
                kept_issue.open = True
            removed.extend((issue, kept_signal, len(group)) for issue, _ in group[1:])
        if not removed:
            continue
        out["cases"] += 1
        out["members_removed"] += len(removed)
        gone = [f"{close_reasons.SIGNAL_SOURCE}:{issue.external_id}" for issue, _, _ in removed]
        events_gone = await db.scalar(
            select(func.count(CtemCaseEvent.id)).where(
                CtemCaseEvent.case_id == case_id,
                CtemCaseEvent.kind.in_(MEMBER_EVENT_KINDS),
                CtemCaseEvent.issue.in_(gone),
            )
        )
        out["events_removed"] += int(events_gone or 0)
        if dry_run:
            continue
        await db.execute(
            delete(CtemCaseEvent)
            .where(
                CtemCaseEvent.case_id == case_id,
                CtemCaseEvent.kind.in_(MEMBER_EVENT_KINDS),
                CtemCaseEvent.issue.in_(gone),
            )
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            delete(CtemCaseIssue)
            .where(CtemCaseIssue.id.in_([issue.id for issue, _, _ in removed]))
            .execution_options(synchronize_session=False)
        )
        # The kept member's join row says how many signals joined (one row per CVE and asset).
        joined = {f"{close_reasons.SIGNAL_SOURCE}:{signal.id}": n for _, signal, n in removed}
        for member, count in joined.items():
            event = (
                await db.execute(
                    select(CtemCaseEvent)
                    .where(
                        CtemCaseEvent.case_id == case_id,
                        signal_joins.signal_joined_clause(),
                        CtemCaseEvent.issue == member,
                    )
                    .order_by(CtemCaseEvent.at)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if event is not None:
                event.reason = f"{count} signals joined (#6301)"
        case = await db.get(CtemCase, case_id)
        pinned = list(case.pinned_issues or []) if case is not None else []
        if case is not None and set(pinned) & set(gone):
            renamed = {
                f"{close_reasons.SIGNAL_SOURCE}:{issue.external_id}": f"{close_reasons.SIGNAL_SOURCE}:{kept.id}"
                for issue, kept, _ in removed
            }
            case.pinned_issues = list(dict.fromkeys(renamed.get(p, p) for p in pinned))
        await db.flush()
    if dry_run:
        out["members_after"] = members_before - out["members_removed"]
        out["signal_events_after"] = events_before - out["events_removed"]
    else:
        out["members_after"], out["signal_events_after"] = await _counts(db, organization_id)
    logger.info("CTEM #6301 case issue fold: %s", out)
    return out


async def split_devices(db: AsyncSession, organization_id: uuid.UUID, *, dry_run: bool = True) -> dict[str, Any]:
    """Undo, on the open cases, the folds of one device's signal into the issue of another (#6688); dry run unless told.

    Only a signal whose device the inventory knows, folded into the issue of another device it knows, is moved: into
    the issue its own device has on the case, else into one of its own, open unless its source closed the finding. An
    issue a person closed stays that person's word: the one taken out of it is closed too. A closed case is never
    read. Answers ``cases_split``, ``issues_added`` and ``signals_moved``; a second run writes nothing. The caller
    commits.
    """
    from app.models.ctem_case import OPEN_STATES

    out: dict[str, Any] = {"dry_run": dry_run, "cases_split": 0, "issues_added": 0, "signals_moved": 0}
    signal_id = cast(CtemSignal.id, String)
    own_row = select(CtemCaseIssue.id).where(
        CtemCaseIssue.case_id == CtemSignal.case_id,
        CtemCaseIssue.source == close_reasons.SIGNAL_SOURCE,
        CtemCaseIssue.external_id == signal_id,
    )
    cases = (
        await db.execute(
            select(CtemSignal.case_id)
            .join(CtemCase, CtemCase.id == CtemSignal.case_id)
            .where(
                CtemSignal.organization_id == organization_id,
                CtemCase.organization_id == organization_id,
                CtemCase.state.in_(OPEN_STATES),
                ~own_row.exists(),
            )
            .distinct()
        )
    ).scalars()
    for case_id in sorted((c for c in cases if c is not None), key=str):
        added, moved = await _split_case(db, organization_id, case_id, dry_run=dry_run)
        out["cases_split"] += bool(added or moved)
        out["issues_added"] += added
        out["signals_moved"] += moved
    logger.info("CTEM #6688 case issues split by device: %s", out)
    return out


async def _split_case(
    db: AsyncSession, organization_id: uuid.UUID, case_id: uuid.UUID, *, dry_run: bool
) -> tuple[int, int]:
    """:func:`split_devices` on one case: ``(issues added, signals moved to an issue)``."""
    signals = list(
        (
            await db.execute(
                select(CtemSignal)
                .where(CtemSignal.organization_id == organization_id, CtemSignal.case_id == case_id)
                .order_by(CtemSignal.first_seen_at, CtemSignal.id)
            )
        ).scalars()
    )
    rows = {
        row.external_id: row
        for row in (
            await db.execute(
                select(CtemCaseIssue).where(
                    CtemCaseIssue.case_id == case_id, CtemCaseIssue.source == close_reasons.SIGNAL_SOURCE
                )
            )
        ).scalars()
    }
    devices = await advisory_members.devices_of(db, organization_id, signals)
    members = [s for s in signals if str(s.id) in rows]
    by_id = {str(s.id): s for s in members}
    of_device: dict[advisory_members.Identity, str] = {}
    of_names: dict[advisory_members.Identity, CtemSignal] = {}
    for member in members:
        if (identity := advisory_members.member_identity(member, devices)) is not None:
            of_device.setdefault(identity, str(member.id))
        if (names := advisory_members.member_identity(member)) is not None:
            of_names.setdefault(names, member)
    added = moved = 0
    now = datetime.now(UTC)
    for signal in signals:
        identity, names = advisory_members.member_identity(signal, devices), advisory_members.member_identity(signal)
        if (
            str(signal.id) in rows
            or identity is None
            or names is None
            or case_signal_devices.device_of(signal) not in devices
        ):
            continue
        decision = signal.decision if isinstance(signal.decision, dict) else {}
        ref = str(decision.get(advisory_members.FOLDED_INTO) or "")
        # A signal the first boot repair folded names no member: the one of the same names is the one it took.
        into = by_id.get(ref.partition(":")[2]) if ref else of_names.get(names)
        if (
            into is None
            or case_signal_devices.device_of(into) not in devices
            or advisory_members.member_identity(into, devices) == identity
        ):
            continue
        target = of_device.get(identity)
        added, moved = added + (target is None), moved + 1
        of_device.setdefault(identity, str(signal.id))
        if dry_run:
            continue
        if target is not None:
            signal.decision = {**decision, advisory_members.FOLDED_INTO: f"{close_reasons.SIGNAL_SOURCE}:{target}"}
            continue
        signal.decision = {k: v for k, v in decision.items() if k != advisory_members.FOLDED_INTO}
        is_open = await _open_on_its_own(db, signal, rows[str(into.id)])
        db.add(
            CtemCaseIssue(case_id=case_id, source=close_reasons.SIGNAL_SOURCE, external_id=str(signal.id), open=is_open)
        )
        event = {
            "case_id": case_id,
            "actor": "system",
            "at": now,
            "issue": f"{close_reasons.SIGNAL_SOURCE}:{signal.id}",
        }
        # Never ``signal``: this one joined the case long ago (#6714), only its issue is new.
        db.add(CtemCaseEvent(**event, kind="issue_added", reason=SPLIT_REASON))
    if not dry_run and moved:
        await db.flush()
    return added, moved


async def _open_on_its_own(db: AsyncSession, signal: CtemSignal, member: CtemCaseIssue) -> bool:
    """Whether the issue taken out of *member* for *signal* is open: its finding is, and no person closed *member*."""
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    if decision.get(CLOSED_AT_SOURCE):
        return False
    if CLOSED_AT_SOURCE not in decision and await _ended_findings(db, [signal]):
        return False
    if member.open:
        return True
    closer = await db.scalar(
        select(CtemCaseEvent.actor)
        .where(
            CtemCaseEvent.case_id == member.case_id,
            CtemCaseEvent.issue == f"{close_reasons.SIGNAL_SOURCE}:{member.external_id}",
            CtemCaseEvent.kind == "issue_closed",
        )
        .order_by(CtemCaseEvent.at.desc())
        .limit(1)
    )
    return closer in (None, "system")


async def _upgrade_done() -> bool | None:
    """Whether the boot repair already ran for this version; ``None`` when Redis cannot say."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM case issue fold: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM case issue fold: marker not written (%s)", format_exception_message(exc))


async def _claim_attempt() -> bool:
    """Record this attempt; False when one was recorded within :data:`UPGRADE_RETRY_SECONDS` (True when unreadable)."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        taken = await client.set(UPGRADE_ATTEMPT_KEY, datetime.now(UTC).isoformat(), nx=True, ex=UPGRADE_RETRY_SECONDS)
        return bool(taken)
    except Exception as exc:
        logger.warning("CTEM case issue fold: attempt not recorded (%s)", format_exception_message(exc))
        return True


async def run_upgrade_repair() -> dict[str, int]:
    """#6301: fold the duplicate case members of every organization once per repair version, at boot.

    One replica at a time (a session advisory lock), on the maintenance engine; the dry run is logged
    first, then the fold, one organization per transaction, with the before / after counts of each.
    An organization whose repair fails is logged and the next one runs; the marker is written only
    when every organization was repaired. Never raises; answers the summed counts.
    """
    from app.core.database import maintenance_session as async_session
    from app.models.organization import Organization

    names = ("cases", "members_removed", "events_removed", "cases_split", "issues_added", "signals_moved")
    totals: dict[str, int] = {"organizations": 0, **dict.fromkeys(names, 0)}
    try:
        if await _upgrade_done():
            return totals
        if not await _claim_attempt():
            logger.info("CTEM case issue fold %s: attempted recently, not started again", UPGRADE_REPAIR_VERSION)
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                org_ids = list((await lock_db.execute(select(Organization.id))).scalars())
                failed = 0
                for org_id in org_ids:
                    try:
                        async with async_session() as db:
                            await repair_duplicate_members(db, org_id, dry_run=True)
                            out = await repair_duplicate_members(db, org_id, dry_run=False)
                            await split_devices(db, org_id, dry_run=True)
                            out |= await split_devices(db, org_id, dry_run=False)
                            await db.commit()
                    except Exception as exc:
                        failed += 1
                        logger.error(
                            "CTEM case issue fold %s failed on organization %s: %s",
                            UPGRADE_REPAIR_VERSION,
                            org_id,
                            format_exception_message(exc),
                        )
                        continue
                    totals["organizations"] += 1
                    if out.get("members_removed"):
                        logger.info(
                            "CTEM case issue fold %s on organization %s: signal members %s -> %s, "
                            "signal history rows %s -> %s, cases=%s",
                            UPGRADE_REPAIR_VERSION,
                            org_id,
                            out.get("members_before"),
                            out.get("members_after"),
                            out.get("signal_events_before"),
                            out.get("signal_events_after"),
                            out.get("cases"),
                        )
                    for name in names:
                        totals[name] += int(out.get(name) or 0)
                if not failed:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6301 case issue fold at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM case issue fold at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "CLOSED_AT_SOURCE",
    "UPGRADE_REPAIR_VERSION",
    "mark_source_state",
    "member_of",
    "open_at_source",
    "repair_duplicate_members",
    "run_upgrade_repair",
    "split_devices",
]
