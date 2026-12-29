# SPDX-License-Identifier: Apache-2.0

"""The vulnerability policy of the scope gate over the open cases, as a dry run (#4125, slice 4).

The gate weighs a code flaw or a new vulnerability on its own severity, dependency scope and
scores since #4127; the cases it opened before that are still open. :func:`preview` decides
again, with the gate of today and without writing anything, every signal bound to an open
``code_flaw`` or ``new_vulnerability`` case, and counts the cases whose every signal would no
longer open a case: by the outcome and reason of the decision, and by repository. It never
moves a signal or a case: the count is what a person reads before deciding a purge.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from functools import partial
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

logger = logging.getLogger(__name__)

#: Open cases one preview reads at most, oldest id first; the answer's ``next_cursor`` continues.
PREVIEW_PAGE = 500
#: The seconds one preview spends deciding before it answers what it counted and the next cursor.
PREVIEW_DEADLINE_SECONDS = 60.0
#: The repository a case is counted under when none of its signals names one.
NO_REPOSITORY = "(none)"
#: The signal states the preview prefetches the OpenCTI reads of: the gated states and the
#: ``case_opened`` rows bound to an open case, which the gate's own prefetch skips (#4144 review).
PREVIEW_READ_STATES: tuple[str, ...] = (*store.GATED_STATES, "case_opened")


async def _case_page(
    db: AsyncSession, *, organization_id: uuid.UUID, after: uuid.UUID | None, size: int
) -> tuple[int, list[uuid.UUID]]:
    """The open vulnerability cases (not demo): their count, and at most *size* ids after *after*."""
    where = (
        CtemCase.organization_id == organization_id,
        CtemCase.state.in_(OPEN_STATES),
        CtemCase.demo.is_(False),
        CtemCase.trigger_path.in_(sorted(gate.VULNERABILITY_PATHS)),
    )
    total = int((await db.execute(select(func.count()).select_from(CtemCase).where(*where))).scalar_one() or 0)
    statement = select(CtemCase.id).where(*where)
    if after is not None:
        statement = statement.where(CtemCase.id > after)
    return total, list((await db.execute(statement.order_by(CtemCase.id).limit(size))).scalars())


async def _members(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CtemSignal]]:
    """The signals bound to each of *case_ids*."""
    members: dict[uuid.UUID, list[CtemSignal]] = defaultdict(list)
    if case_ids:
        rows = (await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_(case_ids)))).scalars().all()
        for row in rows:
            if row.case_id is not None:
                members[row.case_id].append(row)
    return members


def _repository(signal: CtemSignal) -> str:
    """The repository a signal's evidence names (a Dependabot or code scanning alert), else ``""``."""
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    return str(evidence.get("repository") or "").strip()


def case_verdict(outcomes: list[tuple[str, str]]) -> tuple[str, str] | None:
    """What the gate of today makes of a case from its signals' ``(outcome, reason_code)`` (pure).

    ``None`` when one signal still opens a case (the case stays). Otherwise the case would leave
    the open states: ``watchlist`` when one signal lands there, then ``to_validate`` (#4876: an
    inferred version waits for a source to read it), else ``discarded``; the reason is the most
    frequent reason of the signals that land in that outcome (the first one on a tie).
    """
    if not outcomes or any(outcome == "case" for outcome, _ in outcomes):
        return None
    landed = {o for o, _ in outcomes}
    outcome = next((o for o in ("watchlist", "to_validate") if o in landed), "discarded")
    reasons = Counter(code or "unknown" for o, code in outcomes if o == outcome)
    return outcome, reasons.most_common(1)[0][0]


async def _decide(
    db: AsyncSession,
    row: CtemSignal,
    *,
    profile: Any,
    links: Any,
    scenarios: gate.ScenarioIndex,
    today: Any,
) -> gate.Decision:
    """The gate's decision on *row* today; the row is never written."""
    facts = store.facts_of(row)
    facts = await store._with_remote_software(db, row, facts, profile, links, remote=False)
    related = await store.related_signals(db, row)
    resolution = await store.resolve_off_loop(profile, facts, links)
    reading = await store.accepted_reading(db, row, facts, resolution, now=datetime.now(UTC))
    accepted = await store.accepted_reason(db, reading)
    return await asyncio.to_thread(
        partial(
            gate.decide,
            profile,
            facts,
            related=related,
            scenarios=scenarios,
            primary_assets=links,
            today=today,
            resolution=resolution,
            accepted=accepted,
        )
    )


async def _decide_quietly(
    db: AsyncSession,
    row: CtemSignal,
    *,
    profile: Any,
    links: Any,
    scenarios: gate.ScenarioIndex,
    today: Any,
) -> tuple[str, str]:
    """The gate's ``(outcome, reason_code)`` on *row* today; the row is never written."""
    decision = await _decide(db, row, profile=profile, links=links, scenarios=scenarios, today=today)
    return decision.outcome, str(decision.record.get("reason_code") or "")


async def preview(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID | None,
    limit: int | None = None,
    cursor: str | None = None,
    seconds: float | None = None,
    clock: Any = time.monotonic,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The dry run of the vulnerability policy over the open vulnerability cases; nothing is written.

    Reads at most *limit* open, non-demo ``code_flaw`` and ``new_vulnerability`` cases after
    *cursor* (oldest id first) and decides their signals until *seconds* run out (the first case
    always). The answer: ``cases_read``, ``cases_total`` (the whole selection), ``would_close``
    (cases whose every signal no longer opens one), ``stay``, ``undecided`` and ``undecided_case_ids``
    (#7021: cases with a signal whose related signals were not all read in time), ``by_outcome``, ``by_reason``,
    ``by_repository`` (``{repository: {reason: count}}``), ``deferred`` (cases the deadline left),
    ``next_cursor`` (``None`` at the end) and ``truncated``: never a silent cap.
    """
    after: uuid.UUID | None = None
    if cursor:
        try:
            after = uuid.UUID(str(cursor))
        except ValueError:
            raise ValueError("cursor must be the next_cursor a previous preview answered") from None
    size = max(1, min(int(limit or PREVIEW_PAGE), store.MAX_BULK))
    deadline = clock() + (PREVIEW_DEADLINE_SECONDS if seconds is None else max(0.0, float(seconds)))
    total, case_ids = await _case_page(db, organization_id=organization_id, after=after, size=size + 1)
    more = len(case_ids) > size
    case_ids = case_ids[:size]
    members = await _members(db, case_ids)
    profile = await store._profile(db, organization_id)
    links = await store._primary_assets(db, organization_id)
    every = [row for case_id in case_ids for row in members.get(case_id, [])]
    await store.prepare_cve_reads(
        db,
        every,
        profiles={organization_id: profile},
        links={organization_id: links},
        release=False,
        states=PREVIEW_READ_STATES,
    )
    today = (now or datetime.now(UTC)).date()
    by_reader: dict[uuid.UUID | None, gate.ScenarioIndex] = {}
    by_outcome: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    by_repository: dict[str, Counter[str]] = defaultdict(Counter)
    undecided: list[str] = []
    read = stay = 0
    for index, case_id in enumerate(case_ids):
        if index and clock() >= deadline:
            break
        outcomes: list[tuple[str, str]] = []
        read += 1
        try:
            for row in members.get(case_id, []):
                reader = store.scenario_reader(row, user_id)
                if reader not in by_reader:
                    by_reader[reader] = await store.read_scenarios(db, user_id=reader)
                outcomes.append(
                    await _decide_quietly(
                        db, row, profile=profile, links=links, scenarios=by_reader[reader], today=today
                    )
                )
        except store.RelatedReadUnfinishedError:
            # #7021: one signal of the case is undecided: the case is neither ``would_close`` nor ``stay``.
            undecided.append(str(case_id))
            continue
        verdict = case_verdict(outcomes)
        if verdict is None:
            stay += 1
            continue
        outcome, reason = verdict
        by_outcome[outcome] += 1
        by_reason[reason] += 1
        repos = sorted({r for r in map(_repository, members.get(case_id, [])) if r}) or [NO_REPOSITORY]
        by_repository[repos[0]][reason] += 1
    # Nothing the preview read is kept: no signal row is written, and the session is left clean.
    await db.rollback()
    deferred = len(case_ids) - read
    next_cursor = str(case_ids[read - 1]) if case_ids and (deferred or more) else None
    return {
        "dry_run": True,
        "cases_total": total,
        "cases_read": read,
        "would_close": sum(by_outcome.values()),
        "stay": stay,
        "undecided": len(undecided),
        "undecided_case_ids": undecided,
        "by_outcome": dict(by_outcome),
        "by_reason": dict(by_reason),
        "by_repository": {repo: dict(counts) for repo, counts in sorted(by_repository.items())},
        "deferred": deferred,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }


# ── apply (#4444) ──────────────────────────────────────────────────────

#: Open cases one apply call reads at most, oldest id first; ``next_cursor`` continues.
APPLY_PAGE = 200
#: The open states an apply may close: a case whose remediation a person chose (``remediating``,
#: ``validating``) is never moved by it.
APPLY_STATES: tuple[str, ...] = ("new", "analyzing", "waiting_decision")
#: The reason code written on the signals of a case the apply closed, and the history lead.
APPLY_REASON_CODE = "below_vulnerability_policy"
APPLY_LEAD = "vulnerability policy backfill (#4444)"
#: The reason codes of the vulnerability side of the policy (#4125): an apply closes a case only when
#: every signal leaves on one of them, never on a scenario, scope or criticality read it cannot vouch
#: for (a boot pass reads the risk scenarios of no user), nor on a score that was not read (``score_missing``).
POLICY_CODES: frozenset[str] = frozenset({"score_below_policy", "below_severity_floor", "dev_dependency"})
#: #4876: a decision that leaves on ``version_not_verified`` closes a case only when the recorder itself said the
#: version was inferred (``reconcile.version_basis``): a fact of the signal, not an inventory read the boot could miss.
INFERRED_VERSION_CODE = "version_not_verified"


def _policy_leaves(record: dict[str, Any]) -> bool:
    """Whether *record* leaves on a reason the apply may close a case on (pure)."""
    code = str(record.get("reason_code") or "")
    if code in POLICY_CODES:
        return True
    basis = (record.get("reconcile") or {}).get("version_basis")
    # #5986: ``none``: the recording agent stated no version fact, a fact of the signal as ``inferred`` is.
    return code == INFERRED_VERSION_CODE and basis in ("inferred", gate.NO_VERSION_BASIS)


async def _apply_cases(
    db: AsyncSession, *, organization_id: uuid.UUID, after: uuid.UUID | None, size: int
) -> tuple[int, list[CtemCase]]:
    """The open vulnerability cases no person decided (not demo): count and a page.

    A case with a validation plan is read too (#4466): a scoping close owes no re-test, so it closes
    ``not_relevant`` the same way, its plan ended with a history note.
    """
    where = (
        CtemCase.organization_id == organization_id,
        CtemCase.state.in_(APPLY_STATES),
        CtemCase.demo.is_(False),
        CtemCase.trigger_path.in_(sorted(gate.VULNERABILITY_PATHS)),
    )
    total = int((await db.execute(select(func.count()).select_from(CtemCase).where(*where))).scalar_one() or 0)
    statement = select(CtemCase).where(*where)
    if after is not None:
        statement = statement.where(CtemCase.id > after)
    return total, list((await db.execute(statement.order_by(CtemCase.id).limit(size))).scalars())


async def _open_members(db: AsyncSession, case_id: uuid.UUID) -> list[Any]:
    """The open members (``CtemCaseIssue`` rows) of *case_id*."""
    from app.models.ctem_case import CtemCaseIssue

    rows = (
        (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id, CtemCaseIssue.open.is_(True))))
        .scalars()
        .all()
    )
    return list(rows)


def score_lookup_settled(record: dict[str, Any]) -> bool:
    """Whether the OpenCTI score read behind *record* settled (pure).

    A policy reason is only valid once KEV was ruled out; KEV and EPSS come from OpenCTI when the evidence
    lacks a score, so a read that failed or timed out (OpenCTI unreachable at boot) leaves ``cve_kev``
    false and must never close a case. A record with no ``score_lookup`` needed no read.
    """
    reconcile = record.get("reconcile") or {}
    return reconcile.get("score_lookup", gate.LOOKUP_READ) in gate.LOOKUP_SETTLED


def policy_closes(decisions: list[tuple[Any, Any]]) -> bool:
    """Whether every decision leaves on a reason of the vulnerability policy (:data:`POLICY_CODES`) on a settled
    score read (:func:`score_lookup_settled`), pure."""
    return bool(decisions) and all(
        d.outcome != "case" and _policy_leaves(d.record) and score_lookup_settled(d.record) for _, d in decisions
    )


def evidence_line(signal_id: Any, record: dict[str, Any]) -> str:
    """One history line for a re-decided signal: its id, reason code and each check that did not pass (pure)."""
    checks = [c for c in record.get("policy_checks") or [] if isinstance(c, dict) and c.get("passed") is False]
    parts = [
        f"{c.get('rule')}={c.get('value')} (threshold {c.get('threshold')})" if "threshold" in c else str(c.get("rule"))
        for c in checks
    ]
    code = str(record.get("reason_code") or "unknown")
    return f"signal {signal_id}: {code}" + (f" [{', '.join(parts)}]" if parts else "")


async def apply(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID | None,
    actor: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    seconds: float | None = None,
    clock: Any = time.monotonic,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Decide again the open vulnerability cases opened before #4125, and close those today's gate keeps out.

    The write side of :func:`preview` (#4444). Reads at most *limit* open, non-demo ``code_flaw`` /
    ``new_vulnerability`` cases in ``new``, ``analyzing`` or ``waiting_decision`` (with or without a
    validation plan, #4466), after *cursor*, until *seconds* run out (the first case always). For each one:

    - one signal still opens a case, or a member of another source is open: ``unchanged``;
    - every signal leaves, and the case's gate waits for a person (#3802): the close is proposed in
      the case history once (``close_proposed``), the person decides;
    - every signal leaves, no gate held: the case resolves ``not_relevant`` (``re_decided``), its
      gates, timers and open evidence requests cancelled, each signal member closed with its new
      decision record (the failed policy checks in the history line), the signal re-keyed so a
      later sighting is gated again; a validation plan ends with a history note (#4466).

    A case that raises is rolled back alone and counted in ``errors``. Idempotent: a closed case
    leaves the selection, a proposal is written once. The caller commits, then publishes ``pending``.
    """
    from app.services.ctem.cases import case_asset_retire as retire
    from app.services.ctem.cases import case_rescope as rescope
    from app.services.ctem.cases import case_topics
    from app.services.ctem.cases import cases as rules
    from app.services.ctem.cases.case_delete import cancel_case_work
    from app.services.ctem.cases.close_cancel import answer_open_evidence_requests
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import case_events
    from app.services.ctem.scoping import case_history, open_cases, pending_events, same_upgrade
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    after: uuid.UUID | None = None
    if cursor:
        try:
            after = uuid.UUID(str(cursor))
        except ValueError:
            raise ValueError("cursor must be the next_cursor a previous apply answered") from None
    size = max(1, min(int(limit or APPLY_PAGE), APPLY_PAGE))
    deadline = clock() + (PREVIEW_DEADLINE_SECONDS if seconds is None else max(0.0, float(seconds)))
    at = now or datetime.now(UTC)
    total, cases = await _apply_cases(db, organization_id=organization_id, after=after, size=size + 1)
    more = len(cases) > size
    cases = cases[:size]
    members = await _members(db, [c.id for c in cases])
    profile = await store._profile(db, organization_id)
    links = await store._primary_assets(db, organization_id)
    every = [row for c in cases for row in members.get(c.id, [])]
    await store.prepare_cve_reads(
        db,
        every,
        profiles={organization_id: profile},
        links={organization_id: links},
        release=False,
        states=PREVIEW_READ_STATES,
    )
    today = at.date()
    by_reader: dict[uuid.UUID | None, gate.ScenarioIndex] = {}
    by_reason: Counter[str] = Counter()
    pending = pending_events.PendingEvents()
    closed: list[str] = []
    proposed: list[str] = []
    errors: list[str] = []
    read = unchanged = gates_cancelled = plans_ended = 0
    who = actor or SYSTEM_ACTOR
    for index, case in enumerate(cases):
        if index and clock() >= deadline:
            break
        read += 1
        rows = members.get(case.id, [])
        try:
            async with db.begin_nested():
                decisions: list[tuple[CtemSignal, gate.Decision]] = []
                for row in rows:
                    reader = store.scenario_reader(row, user_id)
                    if reader not in by_reader:
                        by_reader[reader] = await store.read_scenarios(db, user_id=reader)
                    decision = await _decide(
                        db, row, profile=profile, links=links, scenarios=by_reader[reader], today=today
                    )
                    decisions.append((row, decision))
                verdict = case_verdict([(d.outcome, str(d.record.get("reason_code") or "")) for _, d in decisions])
                mine = {str(row.id) for row, _ in decisions}
                open_rows = await _open_members(db, case.id)
                others = [m for m in open_rows if not (m.source == SIGNAL_SOURCE and m.external_id in mine)]
                if verdict is None or others or not policy_closes(decisions):
                    unchanged += 1
                    continue
                outcome, why = verdict
                lines = [evidence_line(row.id, d.record) for row, d in decisions]
                if await retire._gate_holds(db, case):
                    # #3802: a gate that waits for a person is never bypassed: the close is proposed once,
                    # #4644: as the recommended option of the open decision, so the person closes it in one answer.
                    proposed.append(str(case.id))
                    await retire.propose_close(
                        db,
                        case,
                        reason=(f"{APPLY_LEAD}: {why}; " + "; ".join(lines))[:300],
                        evidence=APPLY_LEAD,
                        resolution=same_upgrade.NOT_RELEVANT,
                        now=at,
                    )
                    continue
                locked = await open_cases.locked_case(db, case.id)
                if locked is None or locked.state not in APPLY_STATES:
                    unchanged += 1
                    continue
                member_reason = f"below the vulnerability policy: {why}"
                if rules.ends_validation_plan(bool(locked.validation_plan), "resolved", same_upgrade.NOT_RELEVANT):
                    # #4466: a scoping close owes no re-test; the plan ends, named in the history.
                    locked.validation_plan = False
                    db.add(
                        case_events.case_event(
                            locked.id,
                            who,
                            "note",
                            at,
                            reason=(
                                f"{rules.VALIDATION_PLAN_ENDED}: {APPLY_LEAD}, {member_reason}; " + "; ".join(lines)
                            )[:2000],
                        )
                    )
                    plans_ended += 1
                for member in open_rows:
                    member.open = False
                    db.add(
                        case_events.case_event(
                            locked.id,
                            who,
                            "issue_closed",
                            at,
                            issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                            evidence=APPLY_LEAD,
                            reason=member_reason,
                        )
                    )
                evidence_text = (f"{APPLY_LEAD}; decided {at.isoformat()}: " + "; ".join(lines))[:4000]
                db.add(
                    case_history.transition(locked, "resolved", at, reason=member_reason, evidence=evidence_text, actor=who)
                )
                locked.resolution_kind = same_upgrade.NOT_RELEVANT
                items, _ = await cancel_case_work(
                    db,
                    locked,
                    item_result=f"Cancelled: CTEM case {locked.id} closed as not relevant ({APPLY_REASON_CODE}: {why}).",
                    timer_outcome=f"cancelled: CTEM case {locked.id} closed as not relevant ({APPLY_REASON_CODE})",
                    now=at,
                    count_decision=True,
                )
                gates_cancelled += len(items)
                await answer_open_evidence_requests(db, locked, now=at)
                for row, decision in decisions:
                    old = str(row.dedupe_key)
                    row.dedupe_key = rescope._rekeyed(old, at)
                    row.evidence = {
                        **(row.evidence if isinstance(row.evidence, dict) else {}),
                        "rescoped": APPLY_REASON_CODE,
                        "key": old,
                    }
                    # As the re-scope (#3950 rollback): the signal stays case_opened, owned by the
                    # resolved case; its decision is the gate of today with what closed the case.
                    row.decision = {
                        **decision.record,
                        "decided_at": at.isoformat(),
                        "backfill": {"by": APPLY_REASON_CODE, "case_outcome": outcome, "case_reason": why},
                    }
                    row.updated_at = at
                by_reason[why] += 1
                closed.append(str(locked.id))
                pending.add(
                    case_topics.CASE_RESOLVED,
                    pending_events.case_data(locked),
                    pending_events.event_id_of(case_topics.CASE_RESOLVED, locked, f"vulnerability-backfill:{at.isoformat()}"),
                )
                pending.verticals.add(locked.vertical)
                pending.frame(locked, "state", at)
        except Exception as exc:  # one case never stops the pass
            errors.append(f"{case.id}: {type(exc).__name__}")
    await db.flush()
    deferred = len(cases) - read
    next_cursor = str(cases[read - 1].id) if cases and (deferred or more) else None
    return {
        "dry_run": False,
        "cases_total": total,
        "cases_read": read,
        "re_decided": len(closed),
        "close_proposed": len(proposed),
        "unchanged": unchanged,
        "errors": len(errors),
        "by_reason": dict(by_reason),
        "case_ids_closed": closed[: rescope.ID_CAP],
        "case_ids_close_proposed": proposed[: rescope.ID_CAP],
        "error_lines": errors[:20],
        "gates_cancelled": gates_cancelled,
        "validation_plans_ended": plans_ended,
        "deferred": deferred,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
        "pending": pending,
    }


#: The repair version the boot run last ran for; a new rule bumps it so the next boot runs again.
#: #4644: the cases proposed before it get the close option on their open decision at the next boot.
#: #4876: the cases opened on a signal whose recorder inferred the version close at the next boot.
#: #5723: the side findings an agent recorded under its own id, held ``score_missing``, are decided again with the
#: evaluator / fallback reader at the next boot.
#: #5986: the cases opened on an agent's signal naming a host with no version fact close at the next boot
#: (``reconcile.version_basis`` ``none``); a case with a running version in range stays.
UPGRADE_REPAIR_VERSION = "5986"
#: The Redis key that records the boot run ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:vulnerability-policy-backfill:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-vulnerability-policy-backfill"
#: Pages one organization's boot run walks at most (200 cases each); the rest waits for an admin call.
UPGRADE_PAGES = 10
#: #4442: batches of ``score_missing`` watchlist signals one organization's boot run decides again at most.
SCORE_MISSING_PAGES = 10
#: #4442: the signals one such batch decides again.
SCORE_MISSING_BATCH = 200


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM vulnerability policy backfill: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM vulnerability policy backfill: marker not written (%s)", format_exception_message(exc))


async def _recheck_score_missing(organization_id: uuid.UUID, since: datetime) -> int:
    """#4442: the ``score_missing`` signals of one organization decided again, batch by batch.

    Each batch commits on its own; a batch that raises is logged and ends the organization's
    walk (the next boot of a new repair version, or the gate's next sighting, takes the rest).
    Answers the signals decided.
    """
    from app.core.database import async_session

    decided = 0
    for _ in range(SCORE_MISSING_PAGES):
        try:
            async with async_session() as db:
                counts = await store.recheck_score_missing(
                    db, organization_id=organization_id, since=since, batch=SCORE_MISSING_BATCH
                )
                await db.commit()
        except Exception as exc:
            logger.warning("CTEM #4442 score_missing recheck stopped: %s", format_exception_message(exc))
            break
        done = sum(count for state, count in counts.items() if state not in ("deferred", "failed"))
        decided += done
        if sum(counts.values()) < SCORE_MISSING_BATCH or not done:
            break
    return decided


async def run_upgrade_repair() -> dict[str, int]:
    """#4444: apply the vulnerability policy to the open vulnerability cases once per repair version, at boot.

    #4442: first, per organization, the ``code_flaw`` / ``new_vulnerability`` watchlist signals held
    with no score read (``score_missing``) are decided again with the effective CVSS (v4, then v3,
    then v2), at most :data:`SCORE_MISSING_PAGES` batches; then the open cases are re-decided, so a
    case whose members were let through on "no score read" is weighed on its v4 score.

    One replica at a time (a session advisory lock); a run already recorded for
    :data:`UPGRADE_REPAIR_VERSION` is skipped. Each page commits on its own and publishes its case
    events; at most :data:`UPGRADE_PAGES` pages per organization, so a large backlog never holds
    the boot (an administrator continues with ``POST /ctem-signals/vulnerability-policy/apply``).
    The apply is idempotent, so a marker Redis could not read only costs a pass that changes nothing.
    Never raises; answers the summed counts.
    """
    from sqlalchemy import text

    from app.core.database import async_session
    from app.models.organization import Organization
    from app.services.ctem.cases import case_publish

    names = ("cases_read", "re_decided", "close_proposed", "unchanged", "errors")
    totals: dict[str, int] = {"organizations": 0, "score_missing_decided": 0, **dict.fromkeys(names, 0)}
    since = datetime.now(UTC)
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
                    totals["score_missing_decided"] += await _recheck_score_missing(org_id, since)
                    cursor: str | None = None
                    for _ in range(UPGRADE_PAGES):
                        async with async_session() as db:
                            out = await apply(db, organization_id=org_id, user_id=None, cursor=cursor)
                            pending = out.pop("pending", None)
                            await db.commit()
                        await case_publish.publish_pending(pending)
                        for name in names:
                            totals[name] += int(out.get(name) or 0)
                        cursor = out.get("next_cursor")
                        if not cursor:
                            break
                    totals["organizations"] += 1
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4444 vulnerability policy backfill at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM vulnerability policy backfill at upgrade not run: %s", format_exception_message(exc))
    return totals
