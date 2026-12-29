# SPDX-License-Identifier: Apache-2.0

"""The open threat cases opened on a reach with no verified version, re-decided once (#6008).

Before #6008 a ``relevant_threat`` signal whose own OpenCTI software list named a product the
profile types skipped the #3198 rule (:func:`ctem_scope_gate.threat_unverified_reach`): the
typed-product exception of ``name_only_reach``, written for CVE signals, answered "reached", and a
P3 case opened on hops none of which was ``version_verified``. The gate of today keeps such a signal
a candidate (``to_validate``, ``unverified_threat_reach``). This backfill walks the open cases those
signals opened and re-decides each with the gate of today:

- a case closes only when EVERY signal member lands ``to_validate`` on ``unverified_threat_reach``
  with ``confidence`` low, ``proven`` false and no kept hop ``version_verified``, and no member of
  another source is open;
- a case the Threat Relevance Analyst scored relevant (its newest ``relevance`` record not settled
  below the bar), a case with a validation or a ticket recorded, a demo case, or a case past
  ``waiting_decision`` (``remediating``, ``validating``, ``accepted_risk``) is never closed;
- a case whose gate waits for a person gets the close proposed (#3802, #4644), never made;
- otherwise the case resolves ``not_relevant`` (never accepted risk) with the reason
  :data:`REASON`, its work cancelled, each signal re-keyed so a later sighting is gated again.

:func:`preview` counts the same cases without writing; :func:`run_upgrade_repair` applies it once per
:data:`UPGRADE_REPAIR_VERSION` at the worker's start (``ctem_upgrade_repairs``) and logs its counts.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.repairs import scope_gate_backfill as policy
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

logger = logging.getLogger(__name__)

#: Open cases one call reads at most, oldest id first; ``next_cursor`` continues.
PAGE = 200
#: The seconds one call spends deciding before it answers what it counted and the next cursor.
DEADLINE_SECONDS = 60.0
#: The open states it may close: a case whose remediation a person chose is never moved.
STATES: tuple[str, ...] = ("new", "analyzing", "waiting_decision")
#: The ``reason_params.kind`` of the gate's #3198 rule (``ctem_scope_gate``).
THREAT_REACH_KIND = "unverified_threat_reach"
#: The reason code written on the signals of a case it closed, and the history lead.
REASON_CODE = "unverified_threat_reach_backfill"
LEAD = "threat reach backfill (#6008)"
#: The reason a closed case carries.
REASON = "threat reach with no verified version (#6008)"


def unverified_threat_reach(record: dict[str, Any] | None) -> bool:
    """Whether a decision record is the #3198 candidate this backfill closes on (pure).

    ``to_validate`` / ``version_not_verified`` with kind :data:`THREAT_REACH_KIND`, confidence low,
    proven false and no kept hop ``version_verified``.
    """
    if not isinstance(record, dict):
        return False
    params = record.get("reason_params") or {}
    reconcile = record.get("reconcile") or {}
    if record.get("outcome") != "to_validate" or record.get("reason_code") != "version_not_verified":
        return False
    if not isinstance(params, dict) or params.get("kind") != THREAT_REACH_KIND:
        return False
    if not isinstance(reconcile, dict) or reconcile.get("confidence") != "low" or reconcile.get("proven"):
        return False
    hops = reconcile.get("primary_assets") or []
    return not any(isinstance(h, dict) and h.get("version_verified") for h in hops)


def case_closes(decisions: list[tuple[Any, Any]]) -> bool:
    """Whether every decision of a case's signals is :func:`unverified_threat_reach` (pure)."""
    return bool(decisions) and all(unverified_threat_reach(d.record) for _, d in decisions)


def person_owned(case: Any) -> bool:
    """Whether a person already acted on *case*: a validation or a ticket recorded (pure)."""
    return bool(getattr(case, "validations", None)) or bool(getattr(case, "tickets", None))


async def scored_relevant(db: AsyncSession, case: Any) -> bool:
    """Whether the analyst's newest relevance record on *case* is not settled below the bar.

    No record: ``False`` (the analyst has not scored it). A record that says not relevant: ``False``.
    Any other record (relevant, or unreadable figures): ``True``, the case is left alone.
    """
    from app.services.ctem.scoping import settled_relevance as settled

    record = await settled.settled_record(db, case)
    if record is None:
        return False
    is_settled, _, _ = settled.settled_score(record)
    return not is_settled


async def _cases(
    db: AsyncSession, *, organization_id: uuid.UUID, after: uuid.UUID | None, size: int
) -> tuple[int, list[CtemCase]]:
    """The open, non-demo threat cases in :data:`STATES`: count and a page after *after*."""
    where = (
        CtemCase.organization_id == organization_id,
        CtemCase.state.in_(STATES),
        CtemCase.demo.is_(False),
        CtemCase.trigger_path.in_(sorted(gate.THREAT_PATHS)),
    )
    total = int((await db.execute(select(func.count()).select_from(CtemCase).where(*where))).scalar_one() or 0)
    statement = select(CtemCase).where(*where)
    if after is not None:
        statement = statement.where(CtemCase.id > after)
    return total, list((await db.execute(statement.order_by(CtemCase.id).limit(size))).scalars())


def _cursor(cursor: str | None) -> uuid.UUID | None:
    if not cursor:
        return None
    try:
        return uuid.UUID(str(cursor))
    except ValueError:
        raise ValueError("cursor must be the next_cursor a previous call answered") from None


async def run(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID | None,
    dry_run: bool,
    actor: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    seconds: float | None = None,
    clock: Any = time.monotonic,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Re-decide one page of open threat cases; close (or, *dry_run*, count) those of #6008.

    The answer: ``cases_total``, ``cases_read``, ``re_decided`` (closed, or would close on a dry run),
    ``close_proposed``, ``unchanged``, ``skipped_relevant``, ``skipped_person``, ``errors``,
    ``case_ids_closed``, ``case_ids_close_proposed``, ``deferred``, ``next_cursor``, ``truncated`` and,
    when written, ``pending`` (the case events the caller publishes after its commit).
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

    after = _cursor(cursor)
    size = max(1, min(int(limit or PAGE), PAGE))
    deadline = clock() + (DEADLINE_SECONDS if seconds is None else max(0.0, float(seconds)))
    at = now or datetime.now(UTC)
    total, cases = await _cases(db, organization_id=organization_id, after=after, size=size + 1)
    more = len(cases) > size
    cases = cases[:size]
    members = await policy._members(db, [c.id for c in cases])
    profile = await store._profile(db, organization_id)
    links = await store._primary_assets(db, organization_id)
    # The threat's software list is read here once (``_decide`` reads no remote): without it the gate
    # of today would see no software and no case could match the #3198 shape.
    await store.prepare_cve_reads(
        db,
        [row for c in cases for row in members.get(c.id, [])],
        profiles={organization_id: profile},
        links={organization_id: links},
        release=False,
        states=policy.PREVIEW_READ_STATES,
    )
    today = at.date()
    by_reader: dict[uuid.UUID | None, gate.ScenarioIndex] = {}
    pending = pending_events.PendingEvents()
    closed: list[str] = []
    proposed: list[str] = []
    errors: list[str] = []
    counts: Counter[str] = Counter()
    read = 0
    who = actor or SYSTEM_ACTOR
    for index, case in enumerate(cases):
        if index and clock() >= deadline:
            break
        read += 1
        if person_owned(case):
            counts["skipped_person"] += 1
            continue
        rows = members.get(case.id, [])
        try:
            async with db.begin_nested():
                if await scored_relevant(db, case):
                    counts["skipped_relevant"] += 1
                    continue
                decisions: list[tuple[CtemSignal, gate.Decision]] = []
                for row in rows:
                    reader = store.scenario_reader(row, user_id)
                    if reader not in by_reader:
                        by_reader[reader] = await store.read_scenarios(db, user_id=reader)
                    decision = await policy._decide(
                        db, row, profile=profile, links=links, scenarios=by_reader[reader], today=today
                    )
                    decisions.append((row, decision))
                mine = {str(row.id) for row, _ in decisions}
                open_rows = await policy._open_members(db, case.id)
                others = [m for m in open_rows if not (m.source == SIGNAL_SOURCE and m.external_id in mine)]
                if others or not case_closes(decisions):
                    counts["unchanged"] += 1
                    continue
                lines = [policy.evidence_line(row.id, d.record) for row, d in decisions]
                if await retire._gate_holds(db, case):
                    # #3802: a gate that waits for a person is never bypassed; #4644: the close is offered.
                    proposed.append(str(case.id))
                    if not dry_run:
                        await retire.propose_close(
                            db,
                            case,
                            reason=(f"{LEAD}: {REASON}; " + "; ".join(lines))[:300],
                            evidence=LEAD,
                            resolution=same_upgrade.NOT_RELEVANT,
                            now=at,
                        )
                    continue
                if dry_run:
                    closed.append(str(case.id))
                    continue
                locked = await open_cases.locked_case(db, case.id)
                if locked is None or locked.state not in STATES:
                    counts["unchanged"] += 1
                    continue
                if rules.ends_validation_plan(bool(locked.validation_plan), "resolved", same_upgrade.NOT_RELEVANT):
                    locked.validation_plan = False
                    db.add(
                        case_events.case_event(
                            locked.id,
                            who,
                            "note",
                            at,
                            reason=(f"{rules.VALIDATION_PLAN_ENDED}: {LEAD}, {REASON}; " + "; ".join(lines))[:2000],
                        )
                    )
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
                            reason=REASON,
                        )
                    )
                evidence_text = (f"{LEAD}; decided {at.isoformat()}: " + "; ".join(lines))[:4000]
                db.add(case_history.transition(locked, "resolved", at, reason=REASON, evidence=evidence_text, actor=who))
                locked.resolution_kind = same_upgrade.NOT_RELEVANT
                await cancel_case_work(
                    db,
                    locked,
                    item_result=f"Cancelled: CTEM case {locked.id} closed as not relevant ({REASON}).",
                    timer_outcome=f"cancelled: CTEM case {locked.id} closed as not relevant ({REASON_CODE})",
                    now=at,
                    count_decision=True,
                )
                await answer_open_evidence_requests(db, locked, now=at)
                for row, decision in decisions:
                    old = str(row.dedupe_key)
                    row.dedupe_key = rescope._rekeyed(old, at)
                    row.evidence = {
                        **(row.evidence if isinstance(row.evidence, dict) else {}),
                        "rescoped": REASON_CODE,
                        "key": old,
                    }
                    row.decision = {
                        **decision.record,
                        "decided_at": at.isoformat(),
                        "backfill": {
                            "by": REASON_CODE,
                            "case_outcome": "to_validate",
                            "case_reason": THREAT_REACH_KIND,
                        },
                    }
                    row.updated_at = at
                closed.append(str(locked.id))
                pending.add(
                    case_topics.CASE_RESOLVED,
                    pending_events.case_data(locked),
                    pending_events.event_id_of(case_topics.CASE_RESOLVED, locked, f"threat-reach-backfill:{at.isoformat()}"),
                )
                pending.verticals.add(locked.vertical)
                pending.frame(locked, "state", at)
        except Exception as exc:  # one case never stops the pass
            errors.append(f"{case.id}: {type(exc).__name__}")
    if dry_run:
        # Nothing the preview read is kept.
        await db.rollback()
    else:
        await db.flush()
    deferred = len(cases) - read
    next_cursor = str(cases[read - 1].id) if cases and (deferred or more) else None
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "cases_total": total,
        "cases_read": read,
        "re_decided": len(closed),
        "close_proposed": len(proposed),
        "unchanged": counts["unchanged"],
        "skipped_relevant": counts["skipped_relevant"],
        "skipped_person": counts["skipped_person"],
        "errors": len(errors),
        "case_ids_closed": closed[:50],
        "case_ids_close_proposed": proposed[:50],
        "error_lines": errors[:20],
        "deferred": deferred,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }
    if not dry_run:
        out["pending"] = pending
    return out


async def preview(db: AsyncSession, **kw: Any) -> dict[str, Any]:
    """The dry run of :func:`run`: what it would close or propose; nothing is written."""
    return await run(db, dry_run=True, **kw)


async def apply(db: AsyncSession, **kw: Any) -> dict[str, Any]:
    """The write side of :func:`run`; the caller commits, then publishes ``pending``."""
    return await run(db, dry_run=False, **kw)


# ── once per repair version, at the worker's start ─────────────────────

#: The repair version the boot run last ran for; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6008"
#: The Redis key that records the boot run ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:threat-reach-backfill:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-threat-reach-backfill"
#: Pages one organization's boot run walks at most (:data:`PAGE` cases each).
UPGRADE_PAGES = 10


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM threat reach backfill: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM threat reach backfill: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#6008: close the open threat cases of an unverified reach once per repair version, at boot.

    One replica at a time (a session advisory lock); a run already recorded for
    :data:`UPGRADE_REPAIR_VERSION` is skipped. Per organization, a dry run first (its counts logged,
    the number the PR's retest reads), then the apply; each page commits on its own and publishes its
    case events; at most :data:`UPGRADE_PAGES` pages per organization. Idempotent: a closed case
    leaves the selection. Never raises; answers the summed counts.
    """
    from sqlalchemy import text

    from app.core.database import async_session
    from app.models.organization import Organization
    from app.services.ctem.cases import case_publish

    names = ("cases_read", "re_decided", "close_proposed", "unchanged", "skipped_relevant", "skipped_person", "errors")
    totals: dict[str, int] = {"organizations": 0, "would_close": 0, **dict.fromkeys(names, 0)}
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
                    cursor: str | None = None
                    for _ in range(UPGRADE_PAGES):
                        async with async_session() as db:
                            dry = await preview(db, organization_id=org_id, user_id=None, cursor=cursor)
                        totals["would_close"] += int(dry.get("re_decided") or 0)
                        cursor = dry.get("next_cursor")
                        if not cursor:
                            break
                    cursor = None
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
        logger.info("CTEM #6008 threat reach backfill at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM threat reach backfill at upgrade not run: %s", format_exception_message(exc))
    return totals
