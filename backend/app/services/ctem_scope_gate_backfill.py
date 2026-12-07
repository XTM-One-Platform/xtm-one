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
import time
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from functools import partial
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.services import ctem_scope_gate as gate
from app.services import ctem_scope_gate_store as store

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
    the open states: ``watchlist`` when one signal lands there, else ``discarded``; the reason is
    the most frequent reason of the signals that land in that outcome (the first one on a tie).
    """
    if not outcomes or any(outcome == "case" for outcome, _ in outcomes):
        return None
    outcome = "watchlist" if any(o == "watchlist" for o, _ in outcomes) else "discarded"
    reasons = Counter(code or "unknown" for o, code in outcomes if o == outcome)
    return outcome, reasons.most_common(1)[0][0]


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
    facts = store.facts_of(row)
    facts = await store._with_remote_software(db, row, facts, profile, links, remote=False)
    related = await store.related_signals(db, row)
    decision = await asyncio.to_thread(
        partial(
            gate.decide,
            profile,
            facts,
            related=related,
            scenarios=scenarios,
            primary_assets=links,
            today=today,
        )
    )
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
    (cases whose every signal no longer opens one), ``stay``, ``by_outcome``, ``by_reason``,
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
    read = stay = 0
    for index, case_id in enumerate(case_ids):
        if index and clock() >= deadline:
            break
        outcomes: list[tuple[str, str]] = []
        for row in members.get(case_id, []):
            reader = store.scenario_reader(row, user_id)
            if reader not in by_reader:
                by_reader[reader] = await store.read_scenarios(db, user_id=reader)
            outcomes.append(
                await _decide_quietly(db, row, profile=profile, links=links, scenarios=by_reader[reader], today=today)
            )
        read += 1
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
        "by_outcome": dict(by_outcome),
        "by_reason": dict(by_reason),
        "by_repository": {repo: dict(counts) for repo, counts in sorted(by_repository.items())},
        "deferred": deferred,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }
