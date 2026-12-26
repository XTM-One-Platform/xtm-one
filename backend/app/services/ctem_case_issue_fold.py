# SPDX-License-Identifier: Apache-2.0

"""#6301: one case issue per CVE x asset, at the join and once over the stored cases.

A case groups its source issues as ``signal`` members (``ctem_case_issues``), one row per member signal,
each with a ``signal`` history row ("A signal joined the case"). Before this change a further signal
about a CVE the case already held on the same assets (a vendor listing one OpenCTI Software per hardware
SKU, a re-sighting under another key) added one more identical row and one more history row: 187 issue
rows and 561 history rows for one CVE on one production case.

The identity of a member is :func:`member_identity`: its source, the CVEs it names and the inventory
assets its decision matched (``ctem_primary_assets.decision_assets``). Two members with one identity
are one issue of the case.

- **At the join** (:func:`open_member_like`, :func:`fold_into_member`, called by
  ``ctem_case_loop._link``): a signal whose identity an open member of the case already has folds into
  that member as a sighting: the member's evidence merged (every product kept), its ``seen_count``
  summed and ``last_seen_at`` widened. The signal is linked to the case (``case_id``, ``case_opened``,
  ``decision.folded_into_member``) but adds no issue row and no history row. A signal that names no CVE
  is compared by its advisory (#6580, :func:`advisory_identity`): the same GHSA id, package, installed
  version, repository, file **and** source entry (:data:`SOURCE_ENTRY_EVIDENCE`: the source's own id of the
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
"""

from __future__ import annotations

import logging
import re
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String, cast, delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The member source of a signal (``ctem_case_loop.SIGNAL_SOURCE``).
SIGNAL_SOURCE = "signal"
#: Open members a join compares against; a case past it joins the signal as its own row (never a wrong fold).
MEMBER_SCAN_LIMIT = 2000
#: The history kinds about one member that go with a folded-away member.
MEMBER_EVENT_KINDS: tuple[str, ...] = ("signal", "issue_closed", "issue_reopened")
#: The decision key naming the member a joining signal folded into.
FOLDED_INTO = "folded_into_member"
#: The evidence key of the source's own id of the entry (repository, branch, image) a finding sits on (#6580).
SOURCE_ENTRY_EVIDENCE = "source_entry"
#: The decision key set (ISO 8601) on a case signal its source closed, removed when the source reopens it (#6580).
CLOSED_AT_SOURCE = "closed_at_source"
_GHSA_ID = re.compile(r"\bGHSA(?:-[0-9a-z]{4}){3}\b", re.IGNORECASE)
#: The evidence keys a source names an advisory id in.
_ADVISORY_KEYS: tuple[str, ...] = ("ghsa_id", "cve", "cve_id", "cves")
UPGRADE_REPAIR_VERSION = "6301b"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:case-issue-fold:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-case-issue-fold"
#: An attempt recorded for this long keeps a restarted worker from starting the scan again (#5703).
UPGRADE_ATTEMPT_KEY = f"ctem:case-issue-fold:{UPGRADE_REPAIR_VERSION}:attempt"
UPGRADE_RETRY_SECONDS = 6 * 3600


def member_identity(signal: Any) -> tuple[str, tuple[str, ...], tuple[str, ...]] | None:
    """``(source, CVEs, assets)`` of a member signal; ``None`` when it names no CVE (pure).

    The source is the signal's provider (lower case), the CVEs every CVE id it names
    (``ctem_case_loop.signal_cves``), the assets the inventory names its decision matched, case folded.
    """
    from app.services.ctem_case_loop import signal_cves
    from app.services.ctem_primary_assets import decision_assets

    cves = tuple(sorted(signal_cves(signal)))
    if not cves:
        return None
    assets = tuple(sorted({a.casefold() for a in decision_assets(getattr(signal, "decision", None))}))
    provider = str(getattr(signal, "source_provider", "") or "").strip().lower()
    return provider, cves, assets


def advisory_ids(signal: Any) -> set[str]:
    """Every GHSA and CVE id *signal* names, upper case (#6580, pure)."""
    from app.services.ctem_case_loop import signal_cves

    held = getattr(signal, "evidence", None)
    evidence: dict[str, Any] = held if isinstance(held, dict) else {}
    values: list[object] = [getattr(signal, "subject_ref", None), getattr(signal, "subject_label", None)]
    for name in _ADVISORY_KEYS:
        raw = evidence.get(name)
        values.extend(raw if isinstance(raw, list) else [raw])
    ghsa = {m.group(0).upper() for v in values if isinstance(v, str) for m in _GHSA_ID.finditer(v)}
    return ghsa | {str(cve).upper() for cve in signal_cves(signal)}


def advisory_identity(signal: Any) -> tuple[str, ...] | None:
    """The identity of a dependency finding known by its GHSA id alone (#6580, pure); ``None`` when a part is unknown.

    ``(source, GHSA ids, package, installed version, repository, file, source entry)``, case folded. A signal
    naming a CVE keeps :func:`member_identity`. The installed version may be empty (unknown on both sides
    compares equal); any other unknown part answers ``None``: the finding is never claimed identical.
    """
    from app.services.ctem_case_loop import affected_package, signal_cves

    evidence = getattr(signal, "evidence", None)
    if not isinstance(evidence, dict) or signal_cves(signal):
        return None

    def said(name: str) -> str:
        return str(evidence.get(name) or "").strip().casefold()

    known = (
        str(getattr(signal, "source_provider", "") or "").strip().lower(),
        " ".join(sorted(advisory_ids(signal))),
        affected_package(evidence).casefold(),
        said("code_repo_name") or said("container_repo_name"),
        said("affected_file"),
        said(SOURCE_ENTRY_EVIDENCE),
    )
    return (*known, said("installed_version")) if all(known) else None


def join_identity(signal: Any) -> tuple[Any, ...] | None:
    """What a joining signal is compared by: its CVE identity, else its advisory identity (#6580, pure)."""
    return member_identity(signal) or advisory_identity(signal)


def unmatched_devices(signal: Any) -> frozenset[str]:
    """The devices *signal* names that its decision matched to no inventory asset, case folded (#6739, pure).

    :func:`member_identity` compares the matched assets alone: two signals on two devices the inventory lacks have the
    same one, and folding them would take one device from the case. A decision that recorded no match reads the evidence.
    """
    from app.services.ctem_primary_assets import decision_unmatched_assets
    from app.services.ctem_settled_devices import named_devices

    held = getattr(signal, "decision", None)
    decision: dict[str, Any] = held if isinstance(held, dict) else {}
    if isinstance(decision.get("reconcile"), dict):
        return frozenset(a.casefold() for a in decision_unmatched_assets(decision, signal))
    kind, ref = getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None)
    return frozenset(named_devices(kind, ref, getattr(signal, "evidence", None)).names)


def _member_join(case_id: Any, *, open_only: bool) -> Any:
    clause = (
        (CtemCaseIssue.case_id == case_id)
        & (CtemCaseIssue.source == SIGNAL_SOURCE)
        & (CtemCaseIssue.external_id == cast(CtemSignal.id, String))
    )
    return clause & CtemCaseIssue.open.is_(True) if open_only else clause


async def open_member_like(db: AsyncSession, signal: CtemSignal, case_id: uuid.UUID) -> CtemSignal | None:
    """The oldest open member signal of *case_id* with the identity of *signal*, else ``None``."""
    identity = join_identity(signal)
    if identity is None:
        return None
    query = (
        select(CtemSignal)
        .join(CtemCaseIssue, _member_join(case_id, open_only=True))
        .where(
            CtemSignal.organization_id == signal.organization_id,
            func.lower(CtemSignal.source_provider) == identity[0],
        )
        .order_by(CtemSignal.first_seen_at, CtemSignal.id)
        .limit(MEMBER_SCAN_LIMIT)
    )
    if signal.id is not None:
        query = query.where(CtemSignal.id != signal.id)
    for row in (await db.execute(query)).scalars():
        if join_identity(row) == identity and unmatched_devices(row) == unmatched_devices(signal):
            return row
    return None


def mark_source_state(signal: CtemSignal, *, closed_at: datetime | None) -> None:
    """Record on *signal* that its source closed it, or (``None``) reopened it (#6580).

    A reopening is stored as a null, not as an absent key: absent means never recorded (:func:`open_at_source`).
    """
    decision = dict(signal.decision) if isinstance(signal.decision, dict) else {}
    decision[CLOSED_AT_SOURCE] = closed_at.isoformat() if closed_at is not None else None
    signal.decision = decision


async def _row_of(db: AsyncSession, case_id: uuid.UUID, external_id: str) -> CtemCaseIssue | None:
    return (
        await db.execute(
            select(CtemCaseIssue).where(
                CtemCaseIssue.case_id == case_id,
                CtemCaseIssue.source == SIGNAL_SOURCE,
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
    ref = str((signal.decision or {}).get(FOLDED_INTO) or "") if isinstance(signal.decision, dict) else ""
    if ref.startswith(f"{SIGNAL_SOURCE}:"):
        row = await _row_of(db, case_id, ref.partition(":")[2])
        if row is not None:
            return row
    identity = member_identity(signal)
    if identity is None:
        return None
    found = await db.execute(
        select(CtemCaseIssue, CtemSignal)
        .join(CtemSignal, _member_join(case_id, open_only=False))
        .where(func.lower(CtemSignal.source_provider) == identity[0])
        .order_by(CtemSignal.first_seen_at, CtemSignal.id)
        .limit(MEMBER_SCAN_LIMIT)
    )
    return next((issue for issue, other in found.all() if member_identity(other) == identity), None)


async def open_at_source(db: AsyncSession, member: CtemCaseIssue) -> int:
    """How many signals standing behind *member* (its own and those folded into it) their source has not closed (#6580).

    A signal closed before the mark existed carries none: its exposure finding, fixed at source, answers for it.
    """
    rows = list(
        (
            await db.execute(
                select(CtemSignal)
                .outerjoin(CtemCaseIssue, _member_join(member.case_id, open_only=False))
                .where(
                    CtemSignal.case_id == member.case_id,
                    (CtemCaseIssue.id.is_(None)) | (cast(CtemSignal.id, String) == member.external_id),
                )
            )
        ).scalars()
    )
    own = next((row for row in rows if str(row.id) == member.external_id), None)
    identity = member_identity(own) if own is not None else None
    ref = f"{SIGNAL_SOURCE}:{member.external_id}"
    count = 0
    unrecorded: list[CtemSignal] = []
    for row in rows:
        decision = row.decision if isinstance(row.decision, dict) else {}
        same = row is own or decision.get(FOLDED_INTO) == ref or (identity and member_identity(row) == identity)
        if not same or decision.get(CLOSED_AT_SOURCE):
            continue
        count += 1
        if CLOSED_AT_SOURCE not in decision:
            unrecorded.append(row)
    return count - await _fixed_findings(db, unrecorded) if unrecorded else count


async def _fixed_findings(db: AsyncSession, signals: list[CtemSignal]) -> int:
    """How many of *signals* (one organization) have an exposure finding at source, none of them open."""
    from app.models.exposure_finding import ExposureFinding
    from app.services.exposure_findings import of_signals

    pairs = [((s.source_provider or "").lower(), s.source_external_id or "") for s in signals]
    wanted = [pair for pair in pairs if all(pair)]
    if not wanted:
        return 0
    found = await db.execute(
        select(func.lower(ExposureFinding.source_provider), ExposureFinding.external_id, ExposureFinding.state).where(
            ExposureFinding.organization_id == signals[0].organization_id, *of_signals(wanted)
        )
    )
    states: dict[tuple[str, str], set[str]] = {}
    for provider, external_id, state in found.all():
        states.setdefault((str(provider), str(external_id)), set()).add(str(state))
    return sum(states.get(pair) == {"fixed"} for pair in pairs)


def fold_into_member(member: CtemSignal, signal: CtemSignal, *, now: datetime) -> None:
    """Record *signal* as a sighting of *member*: evidence merged, count summed, last seen widened."""
    from app.services.ctem_signals import merge_evidence

    member.evidence = merge_evidence(dict(member.evidence or {}), dict(signal.evidence or {}))
    member.seen_count = int(member.seen_count or 1) + int(signal.seen_count or 1)
    if signal.last_seen_at and (member.last_seen_at is None or signal.last_seen_at > member.last_seen_at):
        member.last_seen_at = signal.last_seen_at
    member.updated_at = now
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.decision = {**decision, FOLDED_INTO: f"{SIGNAL_SOURCE}:{member.id}"}


async def _counts(db: AsyncSession, organization_id: uuid.UUID) -> tuple[int, int]:
    """``(signal members, signal history rows)`` over the organization's cases."""
    members = await db.scalar(
        select(func.count(CtemCaseIssue.id))
        .join(CtemCase, CtemCase.id == CtemCaseIssue.case_id)
        .where(CtemCase.organization_id == organization_id, CtemCaseIssue.source == SIGNAL_SOURCE)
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
    from app.services.ctem_cases_store import signal_joined_clause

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
                .where(CtemCase.organization_id == organization_id, CtemCaseIssue.source == SIGNAL_SOURCE)
                .group_by(CtemCaseIssue.case_id)
                .having(func.count(CtemCaseIssue.id) > 1)
            )
        ).scalars()
    )
    for case_id in sorted(crowded, key=str):
        found = (
            await db.execute(
                select(CtemCaseIssue, CtemSignal)
                .join(CtemSignal, _member_join(case_id, open_only=False))
                .where(CtemSignal.organization_id == organization_id)
            )
        ).all()
        groups: dict[tuple[Any, ...], list[tuple[CtemCaseIssue, CtemSignal]]] = defaultdict(list)
        for issue, signal in found:
            identity = member_identity(signal)
            if identity is not None:
                groups[(*identity, unmatched_devices(signal))].append((issue, signal))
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
        gone = [f"{SIGNAL_SOURCE}:{issue.external_id}" for issue, _, _ in removed]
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
        joined = {f"{SIGNAL_SOURCE}:{signal.id}": n for _, signal, n in removed}
        for member, count in joined.items():
            event = (
                await db.execute(
                    select(CtemCaseEvent)
                    .where(CtemCaseEvent.case_id == case_id, signal_joined_clause(), CtemCaseEvent.issue == member)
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
                f"{SIGNAL_SOURCE}:{issue.external_id}": f"{SIGNAL_SOURCE}:{kept.id}" for issue, kept, _ in removed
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

    names = ("cases", "members_removed", "events_removed")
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
    "SOURCE_ENTRY_EVIDENCE",
    "UPGRADE_REPAIR_VERSION",
    "advisory_identity",
    "fold_into_member",
    "join_identity",
    "mark_source_state",
    "member_identity",
    "member_of",
    "open_at_source",
    "open_member_like",
    "repair_duplicate_members",
    "run_upgrade_repair",
]
