# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Platform Health engine (#101 S2, ``dev-docs/platform-health.md`` section 3).

A **check** is a deterministic async function over database rows, counters or
a probe; it answers one :class:`CheckResult` per subject it read, passing or
failing. A **health pass** runs every registered check whose cadence is due and
records the results through :func:`record_results`:

* a failing result opens (or refreshes) the finding of its check and subject,
  whose id is stable (:func:`finding_key`), so a failure seen on every pass is
  one row; it opens only on the :data:`OPEN_AFTER_FAILS`-th failing read in a
  row (#958): before, the row is ``pending``, not scored, not listed, never
  alerted, and a passing read deletes it, so one read caught by a restart opens
  nothing;
* a failing result marked ``in_grace`` (a restart of XTM One or of a module,
  :func:`in_startup_grace`, :func:`apply_grace`) counts towards nothing: it
  refreshes an open finding but never opens one;
* a passing result counts towards resolving an open finding, or one dismissed
  until it resolves: two passes in a row resolve it (:data:`RESOLVE_AFTER_PASSES`)
  and end its dismissal, so a later failure is a new episode (#6611);
* a result marked ``not_read`` (no fresh snapshot, a key the snapshot lacks)
  is neither a failure nor a pass: the findings of its subject stay as they are
  (#6611);
* a dismissal with an end date holds until that date, even when the check passes
  and fails again before it (#7406): not listed as open, not scored, not alerted.
  It ends early only when the problem gets worse than the one dismissed, on
  :data:`OPEN_AFTER_FAILS` reads in a row: a higher severity, or a
  :class:`Measure` :func:`clearly_worse`. At the date, a check that still fails
  reopens the finding and one that passes resolves it.

**Not metered.** A pass is not an assignment run, not an agent run, holds no
``RunContext`` and imports nothing from ``services/quota.py``: a day of passes
changes no agentic quota counter and no agentic execution count (test (d),
``tests/test_health_engine.py``). No model is ever called, so the pass runs in
every edition and mode, AI switched off included.

**Agents and fleets are opt-in** (section 1.2): agent and fleet checks read
:func:`enrolled_agent_ids` alone, which is empty after an upgrade, whatever the
number of agents (test (a)).

**Score** (shown on the page): per module ``100 - 25 x critical - 8 x warning -
1 x info`` over open findings, floored at 0; the overall score is the lowest
module score. A score comes with the checks behind it (:func:`module_states`,
#7330): of a product, the checks of its last agentic round, else its
deterministic checks (``health_check_runs``). A module with no check run and no
open finding has no score ("not checked") and is left out of the overall score;
a product with no registration has no state at all: no score, no finding.
:func:`rollup_day` keeps one row per day and scored module for
:data:`HISTORY_DAYS` days.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Select, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.suite_products import PRODUCT_IDS
from app.models.agent import Agent
from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember
from app.models.health_check import (
    MODULES,
    RUN_FAILED,
    RUN_NO_SUBJECT,
    RUN_NOT_READ,
    RUN_READ,
    STATUS_DISMISSED,
    STATUS_OPEN,
    STATUS_PENDING,
    STATUS_RESOLVED,
    HealthCheckFinding,
    HealthCheckRun,
    HealthScoreDay,
)

logger = logging.getLogger(__name__)

#: Consecutive passing reads that resolve an open finding.
RESOLVE_AFTER_PASSES = 2
#: Consecutive failing reads that open a finding (#958): symmetric with the resolve.
OPEN_AFTER_FAILS = 2
#: After the XTM One process starts, its availability checks open nothing for this long (#958):
#: workers and dependencies are still booting.
STARTUP_GRACE = timedelta(minutes=10)
#: After a module restarts (version changed, or heartbeat back after a gap), its availability
#: checks open nothing for this long (#958).
RESTART_GRACE = timedelta(minutes=10)
#: When this process started (the startup grace is measured from it).
PROCESS_STARTED_AT = datetime.now(UTC)
#: Days of score history kept (7, 30 and 90 day views).
HISTORY_DAYS = 90
#: The penalty per open finding of each severity.
SEVERITY_WEIGHTS: dict[str, int] = {"critical": 25, "warning": 8, "info": 1}
#: The longest dismissal reason kept (characters).
MAX_DISMISSAL_REASON = 500
#: A measure this many times the one dismissed is clearly worse (:func:`clearly_worse`).
WORSE_FACTOR = 2
#: A percentage must also rise by this many points: near 0 or 100, a small move is noise.
WORSE_MIN_POINTS = 10


@dataclass(frozen=True)
class Measure:
    """How bad the problem a check read is, as one number: the higher, the worse.

    A check supplies one when its evidence holds a size (a count, a share, a lag), never the time elapsed
    since an event, which grows by itself. It is what a dismissal with an end date is compared on.
    """

    value: float
    #: A share of 100, compared on what is left before 100 as well.
    percent: bool = False

    def stored(self) -> dict[str, Any]:
        return {"value": self.value, "percent": self.percent}


def clearly_worse(dismissed: dict[str, Any] | None, read: dict[str, Any] | None) -> bool:
    """Whether the measure *read* is clearly worse than the one *dismissed* (both as :meth:`Measure.stored`).

    At least :data:`WORSE_FACTOR` times the dismissed value. A percentage also counts once it is halfway from
    the dismissed value to 100, and always needs :data:`WORSE_MIN_POINTS` points more. Two measures of
    different kinds, a missing one or a dismissed value of zero are not comparable: never worse.
    """
    if not dismissed or not read or bool(dismissed.get("percent")) != bool(read.get("percent")):
        return False
    before, now = float(dismissed.get("value") or 0), float(read.get("value") or 0)
    if before <= 0:
        return False
    if not read.get("percent"):
        return now >= WORSE_FACTOR * before
    return now - before >= WORSE_MIN_POINTS and now >= min(WORSE_FACTOR * before, (before + 100) / 2)


@dataclass(frozen=True)
class CheckResult:
    """What one check read about one subject, passing or not."""

    check_id: str
    module: str
    category: str
    severity: str
    failing: bool
    subject: dict[str, str] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    recommendation: str = ""
    doc_link: str = ""
    #: Read during a restart grace (#958): a failure here never opens a finding.
    in_grace: bool = False
    #: Nothing could be read for this subject (#6611): neither a failure nor a pass. Every finding of the
    #: check whose subject holds these keys (a registration's connectors included) is kept as it is.
    not_read: bool = False
    #: Closes a finding whose subject left the check's scope (:func:`close_out`): nothing was read.
    closing: bool = False
    #: How bad the problem is, when the check can say it as a number (:class:`Measure`).
    measure: Measure | None = None

    def stored_evidence(self) -> dict[str, Any]:
        """The evidence kept on the finding: the check's own, with its measure."""
        return {**self.evidence, **({"measure": self.measure.stored()} if self.measure else {})}


def in_startup_grace(now: datetime, *, started_at: datetime | None = None) -> bool:
    """Whether *now* falls in the startup grace of this XTM One process."""
    since = now - (started_at or PROCESS_STARTED_AT)
    return timedelta(0) <= since < STARTUP_GRACE


def apply_grace(results: Sequence[CheckResult], in_grace: Callable[[CheckResult], bool]) -> list[CheckResult]:
    """*results* with every failing ``availability`` result *in_grace* says is in a restart marked ``in_grace``."""
    return [
        replace(r, in_grace=True) if r.failing and r.category == "availability" and in_grace(r) else r for r in results
    ]


CheckFunction = Callable[[AsyncSession, datetime], Awaitable[Sequence[CheckResult]]]


@dataclass(frozen=True)
class Check:
    """A registered check: its id, module, cadence and function."""

    check_id: str
    module: str
    interval: timedelta
    run: CheckFunction
    #: The security option that switches the check on; ``""`` when it always runs. Off, its card names it (#7563).
    option: str = ""


#: Every registered check, by id. Module slices (S3 onward) register theirs
#: with :func:`register_check` when their module is imported.
_CHECKS: dict[str, Check] = {}
#: When each check last ran in this process. A missed pass after a restart
#: only runs the check once more, which a deterministic read tolerates.
_LAST_RUN: dict[str, datetime] = {}


def register_check(check: Check) -> Check:
    if check.module not in MODULES:
        raise ValueError(f"Unknown health module: {check.module}")
    _CHECKS[check.check_id] = check
    return check


def registered_checks() -> list[Check]:
    return sorted(_CHECKS.values(), key=lambda c: c.check_id)


def finding_key(check_id: str, subject: dict[str, str]) -> str:
    """The stable id of a finding: ``sha256(check_id|subject)`` with the subject's keys sorted."""
    body = check_id + "|" + json.dumps(subject or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode()).hexdigest()


def dismissal_live(row: HealthCheckFinding, now: datetime) -> bool:
    """Whether *row*'s dismissal still holds at *now* (no expiry, or an expiry ahead)."""
    return _dismissal_live(row, now)


def _dismissal_live(row: HealthCheckFinding, now: datetime) -> bool:
    record = row.dismissal or {}
    until = record.get("until")
    if not until:
        return True
    try:
        return datetime.fromisoformat(str(until)) > now
    except ValueError:
        return False


def dismissal_held(row: HealthCheckFinding, now: datetime) -> bool:
    """Whether *row* is dismissed until a date still ahead: passing reads do not end that dismissal."""
    return row.status == STATUS_DISMISSED and bool((row.dismissal or {}).get("until")) and _dismissal_live(row, now)


def worse_than_dismissed(row: HealthCheckFinding, *, severity: str, measure: dict[str, Any] | None = None) -> bool:
    """Whether a failing read is worse than what the dismissal of *row* set aside; call it before the refresh.

    A rise in severity, or a measure :func:`clearly_worse`. A dismissal that recorded no severity (made before
    the rule) is compared with the finding as it stands; one that recorded no measure takes this read's.
    """
    record = dict(row.dismissal or {})
    record["severity"] = record.get("severity") or row.severity
    record["measure"] = record.get("measure") or (row.evidence or {}).get("measure") or measure
    if record != row.dismissal:
        row.dismissal = record
    risen = SEVERITY_WEIGHTS.get(severity, 0) > SEVERITY_WEIGHTS.get(record["severity"], 0)
    return risen or clearly_worse(record["measure"], measure)


async def record_results(
    db: AsyncSession, results: Iterable[CheckResult], *, now: datetime, opened_ids: list[str] | None = None
) -> dict[str, int]:
    """Apply one pass's results to the finding store; counts of ``opened``, ``updated``, ``resolved``.

    A finding opens on the :data:`OPEN_AFTER_FAILS`-th failing read in a row; a
    failing read ``in_grace`` never counts towards it, and a result ``not_read``
    changes nothing. An open finding, or one dismissed until it resolves, resolves on
    the :data:`RESOLVE_AFTER_PASSES`-th passing read in a row, its dismissal cleared.

    A dismissal with an end date holds until that date whatever the check reads. It
    ends early only on the :data:`OPEN_AFTER_FAILS`-th failing read in a row worse than
    what was dismissed (:func:`worse_than_dismissed`): the finding opens as a new
    episode. After the date, a finding whose check passes is resolved.
    The id of every finding opened or reopened is appended to *opened_ids* when given.
    """
    counts = {"opened": 0, "updated": 0, "resolved": 0}
    for result in results:
        if result.not_read:
            continue
        key = finding_key(result.check_id, result.subject)
        row = await db.get(HealthCheckFinding, key)
        if result.failing:
            if row is None:
                if result.in_grace:
                    continue
                row = HealthCheckFinding(
                    id=key,
                    check_id=result.check_id,
                    module=result.module,
                    subject=dict(result.subject),
                    category=result.category,
                    severity=result.severity,
                    status=STATUS_PENDING,
                    evidence=result.stored_evidence(),
                    recommendation=result.recommendation,
                    doc_link=result.doc_link,
                    pass_streak=0,
                    fail_streak=0,
                    first_seen=now,
                    last_seen=now,
                )
                db.add(row)
            if row.status == STATUS_OPEN:
                _refresh(row, result, now)
                counts["updated"] += 1
                continue
            if row.status == STATUS_DISMISSED and _dismissal_live(row, now):
                if dismissal_held(row, now) and not result.in_grace:
                    measure = result.measure.stored() if result.measure else None
                    worse = worse_than_dismissed(row, severity=result.severity, measure=measure)
                    row.fail_streak = (row.fail_streak or 0) + 1 if worse else 0
                    if row.fail_streak >= OPEN_AFTER_FAILS:
                        _open(row, now)
                        counts["opened"] += 1
                        if opened_ids is not None:
                            opened_ids.append(key)
                _refresh(row, result, now)
                continue
            if row.status == STATUS_DISMISSED and row.pass_streak >= RESOLVE_AFTER_PASSES:
                # The end date passed while the check was passing: this failure starts a new episode.
                row.status, row.resolved_at, row.dismissal, row.fail_streak = STATUS_RESOLVED, now, None, 0
                counts["resolved"] += 1
            if result.in_grace:
                continue
            _refresh(row, result, now)
            row.fail_streak = (row.fail_streak or 0) + 1
            if row.fail_streak >= OPEN_AFTER_FAILS:
                _open(row, now)
                counts["opened"] += 1
                if opened_ids is not None:
                    opened_ids.append(key)
        elif row is None:
            continue
        elif row.status in (STATUS_OPEN, STATUS_DISMISSED):
            row.pass_streak, row.fail_streak = row.pass_streak + 1, 0
            if row.pass_streak >= RESOLVE_AFTER_PASSES and not dismissal_held(row, now):
                row.status, row.resolved_at, row.dismissal = STATUS_RESOLVED, now, None
                counts["resolved"] += 1
        elif row.status == STATUS_PENDING:
            # Fail, pass: the failure was not sustained, nothing is kept.
            await db.delete(row)
        else:
            row.fail_streak = 0
    await db.flush()
    return counts


def _open(row: HealthCheckFinding, now: datetime) -> None:
    """Start an open episode of *row*: its dismissal cleared, not alerted yet."""
    row.status, row.resolved_at, row.dismissal = STATUS_OPEN, None, None
    row.opened_at, row.alerted_at, row.fail_streak = now, None, 0


def _refresh(row: HealthCheckFinding, result: CheckResult, now: datetime) -> None:
    row.severity, row.category = result.severity, result.category
    row.evidence, row.last_seen, row.pass_streak = result.stored_evidence(), now, 0
    row.recommendation, row.doc_link = result.recommendation, result.doc_link


async def close_out(db: AsyncSession, check_id: str, read: Sequence[CheckResult]) -> list[CheckResult]:
    """A passing result for each open or dismissed finding of ``check_id`` whose subject left the check's scope.

    The subject is absent from *read* (fixed, paused, deleted, unenrolled): its
    cause is gone for this check, so the engine resolves it after two such reads
    (one dismissed until a date: at that date, since a check that lists only its
    failing subjects reads a fixed subject and a deleted one alike).
    A subject covered by a ``not_read`` result did not leave the scope, it could
    not be read: its finding is kept as it is (#6611).
    """
    seen = {finding_key(r.check_id, r.subject) for r in read}
    not_read = [r.subject.items() for r in read if r.not_read]
    rows = (
        await db.execute(
            select(HealthCheckFinding).where(
                HealthCheckFinding.check_id == check_id,
                HealthCheckFinding.status.in_((STATUS_OPEN, STATUS_DISMISSED)),
            )
        )
    ).scalars()
    return [
        CheckResult(
            check_id=check_id,
            module=row.module,
            category=row.category,
            severity=row.severity,
            failing=False,
            subject=dict(row.subject or {}),
            evidence={"values": {"in_scope": False}},
            doc_link=row.doc_link or "",
            closing=True,
        )
        for row in rows
        if row.id not in seen and not any(scope <= (row.subject or {}).items() for scope in not_read)
    ]


async def dismiss_finding(
    db: AsyncSession,
    finding_id: str,
    *,
    reason: str,
    by: str,
    by_name: str,
    now: datetime,
    until: datetime | None = None,
) -> HealthCheckFinding:
    """Dismiss an open finding with a reason and an optional expiry (the ``fleet_health_dismissals`` pattern).

    With *until*, the dismissal holds until that date unless the problem gets worse than it is now: the
    severity and the measure of the finding are kept with it to compare. Without, two passing reads end it.
    The passing reads are counted from here: one made before the dismissal does not count.
    """
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A dismissal needs a reason.")
    row = await db.get(HealthCheckFinding, finding_id)
    if row is None:
        raise LookupError("Health finding not found")
    row.status, row.pass_streak, row.fail_streak = STATUS_DISMISSED, 0, 0
    row.dismissal = {
        "reason": reason[:MAX_DISMISSAL_REASON],
        "by": by,
        "by_name": by_name,
        "at": now.isoformat(),
        "until": until.isoformat() if until else None,
        "severity": row.severity,
        "measure": (row.evidence or {}).get("measure"),
    }
    await db.flush()
    return row


async def restore_finding(db: AsyncSession, finding_id: str) -> HealthCheckFinding:
    """Bring a dismissed finding back to the open list (its dismissal cleared); the next pass resolves it if it passes.

    A restore starts a new open episode (``opened_at`` now, not alerted): the immediate alert
    waits for the alert window again instead of mailing at once (#958). The evidence keeps the
    date it was read (``last_seen``), and the passing reads are counted from the restore.
    """
    row = await db.get(HealthCheckFinding, finding_id)
    if row is None:
        raise LookupError("Health finding not found")
    if row.status != STATUS_DISMISSED:
        raise ValueError("Only a dismissed finding can be restored.")
    row.status, row.dismissal = STATUS_OPEN, None
    row.pass_streak, row.fail_streak = 0, 0
    row.opened_at, row.alerted_at = datetime.now(UTC), None
    await db.flush()
    return row


def score_from_counts(critical: int, warning: int, info: int) -> int:
    penalty = (
        SEVERITY_WEIGHTS["critical"] * critical
        + SEVERITY_WEIGHTS["warning"] * warning
        + SEVERITY_WEIGHTS["info"] * info
    )
    return max(0, 100 - penalty)


async def open_counts(db: AsyncSession) -> dict[str, dict[str, int]]:
    """Open findings per module and severity; every module present, zeros included."""
    counts = {module: dict.fromkeys(SEVERITY_WEIGHTS, 0) for module in MODULES}
    rows = await db.execute(
        select(HealthCheckFinding.module, HealthCheckFinding.severity, func.count())
        .where(HealthCheckFinding.status == STATUS_OPEN)
        .group_by(HealthCheckFinding.module, HealthCheckFinding.severity)
    )
    for module, severity, count in rows.all():
        counts[module][severity] = int(count)
    return counts


@dataclass(frozen=True)
class ModuleState:
    """One module as its card shows it: open findings by severity, and the checks behind the score."""

    counts: dict[str, int]
    checks_run: int = 0
    #: The checks that had something to read; 0 when none ever ran.
    checks_total: int = 0

    @property
    def score(self) -> int | None:
        """``None`` when no check ran ("not checked"). An open finding is itself a check that ran."""
        if not self.checks_run and not any(self.counts.values()):
            return None
        return score_from_counts(self.counts["critical"], self.counts["warning"], self.counts["info"])


def overall_score(scores: Iterable[int | None]) -> int | None:
    """The lowest module score; a module not checked is left out, ``None`` when none is checked."""
    return min((score for score in scores if score is not None), default=None)


async def connected_modules(db: AsyncSession) -> tuple[str, ...]:
    """:data:`MODULES` without the products no platform is registered for, in display order."""
    from app.models.platform_registration import PlatformRegistration

    registered = set(
        (
            await db.execute(
                select(PlatformRegistration.platform_identifier)
                .where(PlatformRegistration.platform_identifier.in_(PRODUCT_IDS))
                .distinct()
            )
        ).scalars()
    )
    return tuple(m for m in MODULES if m not in PRODUCT_IDS or m in registered)


async def check_coverage(
    db: AsyncSession, *, agents: Collection[uuid.UUID] | None = None
) -> dict[str, tuple[int, int]]:
    """``(checks run, checks that had something to read)`` per module; a module with neither is absent.

    A product's last agentic round (``check_reports.last_round_coverage``) comes first: it holds the
    checks its card lists. Fleets are checked through the agent checks of their members, once a fleet
    is enrolled. *agents*: the enrolled agents the reader may see (every one when ``None``).
    """
    from app.services.health.check_reports import last_round_coverage

    coverage: dict[str, tuple[int, int]] = {}
    rows = await db.execute(
        select(
            HealthCheckRun.module,
            func.count().filter(HealthCheckRun.state == RUN_READ),
            func.count(),
        )
        .where(HealthCheckRun.state != RUN_NO_SUBJECT)
        .group_by(HealthCheckRun.module)
    )
    for module, ran, total in rows.all():
        coverage[module] = (int(ran), int(total))
    if agents is not None and not agents:
        coverage.pop("agents", None)
    if "agents" in coverage:
        members = await enrolled_fleet_member_ids(db)
        if members if agents is None else members & set(agents):
            coverage["fleets"] = coverage["agents"]
    return {**coverage, **await last_round_coverage(db)}


async def checks_off(db: AsyncSession) -> dict[str, list[str]]:
    """The checks each module did not run because their security option is off (``Check.option``), by module."""
    from app.core.security_options import security_option
    from app.services.health import platform_checks  # noqa: F401  (the process serving the page may run no pass)

    off = [c.check_id for c in registered_checks() if c.option and not security_option(c.option)]
    if not off:
        return {}
    rows = await db.execute(
        select(HealthCheckRun.module, HealthCheckRun.check_id)
        .where(HealthCheckRun.check_id.in_(off), HealthCheckRun.state == RUN_NOT_READ)
        .order_by(HealthCheckRun.check_id)
    )
    found: dict[str, list[str]] = {}
    for module, check_id in rows.all():
        found.setdefault(module, []).append(check_id)
    return found


async def module_states(db: AsyncSession) -> dict[str, ModuleState]:
    """The state of every module an administrator sees: a product not connected is absent."""
    counts, coverage = await open_counts(db), await check_coverage(db)
    return {
        module: ModuleState(counts[module], *coverage.get(module, (0, 0))) for module in await connected_modules(db)
    }


async def rollup_day(db: AsyncSession, day: date) -> None:
    """Write today's score row per scored module and drop rows past :data:`HISTORY_DAYS`.

    A module not checked, or not connected, has no row: the history shows no score it did not have.
    """
    states = await module_states(db)
    for module in MODULES:
        state = states.get(module)
        row = await db.get(HealthScoreDay, (day, module))
        if state is None or state.score is None:
            if row is not None:
                await db.delete(row)
            continue
        c = state.counts
        if row is None:
            db.add(HealthScoreDay(day=day, module=module, score=state.score, **c))
        else:
            row.score, row.critical, row.warning, row.info = state.score, c["critical"], c["warning"], c["info"]
    await db.execute(delete(HealthScoreDay).where(HealthScoreDay.day < day - timedelta(days=HISTORY_DAYS)))
    await db.flush()


def _enrolled_fleet_members() -> Select[uuid.UUID | None]:
    return (
        select(FleetMember.agent_id)
        .join(Fleet, Fleet.id == FleetMember.fleet_id)
        .where(Fleet.health_enrolled.is_(True), FleetMember.role == FLEET_ROLE_MEMBER)
    )


async def enrolled_fleet_member_ids(db: AsyncSession) -> frozenset[uuid.UUID]:
    """The home members of the enrolled fleets."""
    rows = (await db.execute(_enrolled_fleet_members())).scalars()
    return frozenset(agent_id for agent_id in rows if agent_id is not None)


async def enrolled_agent_ids(db: AsyncSession) -> frozenset[uuid.UUID]:
    """The agents agent checks read: enrolled one by one, or home members of an enrolled fleet.

    Platform Health's own agents (``health_role``) are never checked. Nothing
    is enrolled by default: on an upgrade this is empty, whatever the count.
    """
    in_enrolled_fleet = _enrolled_fleet_members()
    rows = await db.execute(
        select(Agent.id).where(
            Agent.health_role.is_(None),
            or_(Agent.health_enrolled.is_(True), Agent.id.in_(in_enrolled_fleet)),
        )
    )
    return frozenset(rows.scalars())


def run_state(results: Sequence[CheckResult]) -> str:
    """What a check that did not raise did, from its results (``health_check_runs.state``)."""
    read = [r for r in results if not r.closing]
    if not read:
        return RUN_NO_SUBJECT
    return RUN_NOT_READ if all(r.not_read for r in read) else RUN_READ


async def _record_run(db: AsyncSession, check: Check, state: str, now: datetime) -> None:
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    values = {"module": check.module, "state": state, "ran_at": now}
    await db.execute(
        pg_insert(HealthCheckRun)
        .values(check_id=check.check_id, **values)
        .on_conflict_do_update(index_elements=["check_id"], set_=values)
    )


async def _resolve_disconnected(db: AsyncSession, now: datetime) -> int:
    """Resolve the findings of every product no platform is registered for: nothing is left to check (#7330)."""
    absent = [m for m in MODULES if m not in await connected_modules(db)]
    if not absent:
        return 0
    gone = HealthCheckFinding.module.in_(absent)
    await db.execute(delete(HealthCheckFinding).where(gone, HealthCheckFinding.status == STATUS_PENDING))
    resolved = await db.execute(
        update(HealthCheckFinding)
        .where(gone, HealthCheckFinding.status.in_((STATUS_OPEN, STATUS_DISMISSED)))
        .values(status=STATUS_RESOLVED, resolved_at=now, dismissal=None)
        .returning(HealthCheckFinding.id)
    )
    return len(resolved.scalars().all())


async def run_pass(db: AsyncSession, *, now: datetime, checks: Sequence[Check] | None = None) -> dict[str, int]:
    """Run every due check once and record its results; a failing check is logged, never fatal.

    Each check runs in its own savepoint, so a check that raises undoes only
    its own writes: the results recorded by the checks before it in the same
    pass are kept and committed with the pass. Once committed, the alert emails
    go out (``alerts.send_alerts``, off by default): the immediate email of a
    critical finding open for the alert window, the daily digest; a failure
    there is logged and never fails the pass.
    """
    totals = {"checks": 0, "opened": 0, "updated": 0, "resolved": 0}
    for check in checks if checks is not None else registered_checks():
        last = _LAST_RUN.get(check.check_id)
        if last is not None and now - last < check.interval:
            continue
        _LAST_RUN[check.check_id] = now
        try:
            async with db.begin_nested():
                results = await check.run(db, now)
                counts = await record_results(db, results, now=now)
                await _record_run(db, check, run_state(results), now)
        except Exception:
            logger.exception("Platform Health check %s failed", check.check_id)
            await _record_run(db, check, RUN_FAILED, now)
            continue
        totals["checks"] += 1
        for key, value in counts.items():
            totals[key] += value
    if checks is None:
        # A check this build no longer registers is not one of the module's checks.
        known = [check.check_id for check in registered_checks()]
        await db.execute(delete(HealthCheckRun).where(HealthCheckRun.check_id.not_in(known)))
    totals["resolved"] += await _resolve_disconnected(db, now)
    await rollup_day(db, now.date())
    await db.commit()
    try:
        from app.services.health.alerts import send_alerts

        await send_alerts(db, now=now)
    except Exception:
        logger.exception("Platform Health alert emails failed")
        await db.rollback()
    return totals


async def health_pass_tick(*, now: datetime | None = None) -> dict[str, int]:
    """The scheduler's health pass (``autonomous._run_autonomous_tick_inner``), whatever the AI switch."""
    from app.core.database import async_session
    from app.services.health import (  # noqa: F401  (register the agent, XTM One, OpenCTI, OpenAEV and OpenCRQ checks, 4.1 to 4.5)
        agent_checks,
        openaev_checks,
        opencrq_checks,
        opencti_checks,
        platform_checks,
    )

    async with async_session() as db:
        return await run_pass(db, now=now or datetime.now(UTC))
