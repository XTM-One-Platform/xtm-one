# SPDX-License-Identifier: Apache-2.0

"""#4964: a validation gate needs the OpenAEV scenario its coverage was meant to build.

A threat case records its threat package with the OpenCTI security coverage requested on it
(``ctem_case_loop.record_threat_package``); OpenAEV builds the scenario from that coverage, and the
case records it (``ctem_validation_scenario.record_scenario``). When OpenAEV built none, the loop
used to file the validation decision anyway: a launch card on a test nobody can open.

- :func:`missing_scenario`: the case's package when it carries a coverage and no scenario is recorded.
- :func:`scenario_missing_ask`: the validation card rewritten to a "Scenario missing" card whose options
  never launch (retry the coverage, validate manually, reject and clean up). ``complete_gate_ask`` applies
  it on every write of a validation card, so no launch card exists before a scenario is recorded.
- :func:`check`: the background pass. A case whose coverage was requested more than
  ``ctem_coverage_scenario_watchdog_minutes`` ago with no scenario gets exactly one case note and one
  blind-spot finding linked to the case; a waiting validation card filed before the scenario existed is
  withdrawn and the loop asked to run again, so the card is filed again with the scenario link.
  The ask is a ``ctem_case.rescope_requested`` event raised after the case's commit (#5055): the
  history row alone starts no loop run.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

logger = logging.getLogger(__name__)

#: The first words of the context of a card whose case has no scenario yet.
MISSING_LEAD = "Scenario missing:"
#: The question of that card: none of its options launches anything.
MISSING_QUESTION = "No OpenAEV scenario was built for this threat: how should the case go on?"
#: The options of a card whose scenario is missing (#4964): never a launch.
MISSING_OPTIONS: tuple[dict[str, str], ...] = (
    {
        "key": "A",
        "label": "Retry the coverage",
        "effect": (
            "Send the live security coverage to OpenAEV again so it builds the coverage's own scenario, whose "
            "results flow back to OpenCTI; a new validation gate follows once the scenario is recorded on the case."
        ),
    },
    {
        "key": "B",
        "label": "Validate manually",
        "effect": "A person tests the threat outside OpenAEV and records the result on the case.",
    },
    {
        "key": "C",
        "label": "Reject and clean up",
        "effect": "No validation: turn the coverage's auto enrichment off, keep the Grouping.",
    },
)
#: The reason of the one case note the watchdog writes, followed by the coverage id.
NOTE_MARK = "coverage requested, no scenario"
#: The result of a validation card the pass withdraws.
WITHDRAWN_RESULT = (
    "cancelled: filed before the OpenAEV scenario existed (#4964); the loop files it again once the scenario "
    "is recorded on the case"
)
#: Most cases one pass reads.
MAX_CASES_PER_PASS = 200
_MAX_CONTEXT_CHARS = 800


def missing_scenario(events: list[Any]) -> dict[str, Any] | None:
    """The threat package of the case when it names a coverage and no scenario is recorded, else ``None`` (pure)."""
    from app.services import ctem_cases_view as view_of
    from app.services import ctem_validation_scenario as case_scenario

    package = view_of.threat_package_of(events)
    if not package or not package.get("coverage_id"):
        return None
    if case_scenario.scenario_of(events) is not None:
        return None
    return package


def is_missing_ask(ask: object) -> bool:
    """Whether *ask* is already a "Scenario missing" card (pure)."""
    return isinstance(ask, Mapping) and str(ask.get("context") or "").startswith(MISSING_LEAD)


def missing_line(package: Mapping[str, Any]) -> str:
    """The platform line of a card whose case has no scenario (pure)."""
    name = str(package.get("name") or "the threat package")
    return (
        f"{MISSING_LEAD} the security coverage of {name} was requested and OpenAEV built no scenario, so there is "
        "nothing to launch or review."
    )


def scenario_missing_ask(ask: Mapping[str, Any], package: Mapping[str, Any]) -> dict[str, Any]:
    """*ask* rewritten to the "Scenario missing" card (pure, idempotent): the platform line, then the agent's context."""
    from app.services.decision_ask import full_context, lead_full_context

    out = dict(ask)
    out["question"] = MISSING_QUESTION
    out["options"] = [dict(option) for option in MISSING_OPTIONS]
    out["recommendation"] = "A"
    rest = full_context(out)
    if not rest.startswith(MISSING_LEAD):
        out = lead_full_context(out, missing_line(package), rest, _MAX_CONTEXT_CHARS)
    return out


def watchdog_due(events: list[Any], now: datetime, delay: timedelta) -> dict[str, Any] | None:
    """The package to report when its coverage waits past *delay* with no scenario and no note yet, else ``None`` (pure)."""
    from app.services import ctem_cases as rules

    package = missing_scenario(events)
    if package is None or delay <= timedelta(0):
        return None
    at = rules.as_utc(datetime.fromisoformat(package["at"])) if package.get("at") else None
    if at is None or now - at < delay:
        return None
    marker = f"{NOTE_MARK} ({package['coverage_id']})"
    for event in events:
        reason = str(getattr(event, "reason", "") or "")
        if getattr(event, "kind", None) == "note" and reason.startswith(NOTE_MARK) and marker in reason:
            return None
    return package


def note_text(package: Mapping[str, Any], minutes: int) -> str:
    """The one case note of the watchdog (pure)."""
    return (
        f"{NOTE_MARK} ({package['coverage_id']}) after {minutes} minutes: OpenAEV built no scenario from the "
        "security coverage, so no validation can be launched; retry the coverage or validate manually."
    )[:2000]


def dedupe_key(coverage_id: str) -> str:
    """The dedupe key of the finding of one coverage: one finding per coverage, whatever the passes."""
    return f"blind_spot:openaev:coverage:{coverage_id}"[:300]


async def _record_finding(db: Any, case: Any, package: Mapping[str, Any], text: str, now: datetime) -> None:
    """One blind-spot finding linked to *case*: never a new case, the case it is about already exists."""
    from app.services import ctem_signals

    signal, created = await ctem_signals.record_signal(
        db,
        organization_id=case.organization_id,
        signal=ctem_signals.SignalInput(
            trigger_path="blind_spot",
            source_provider="openaev",
            subject_kind="threat",
            subject_ref=str(package.get("name") or package["coverage_id"]),
            lens="inside",
            subject_label=text[:300],
            observed_at=now,
            evidence={
                "event": "coverage_without_scenario",
                "coverage_id": package["coverage_id"],
                "grouping_id": package.get("grouping_id"),
                "case_id": str(case.id),
                "reason": text,
                ctem_signals.SOURCE_KEY_EVIDENCE: "openaev:coverage-watchdog",
            },
            dedupe_key=dedupe_key(str(package["coverage_id"])),
        ),
        recorded_via="listener",
        recorded_by=ctem_signals.SYSTEM_ACTOR,
        now=now,
    )
    if created:
        signal.case_id = case.id
        signal.state = "case_opened"


async def _open_gates(db: Any, case_id: uuid.UUID) -> list[Any]:
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_control_measurement import GATE_KEY_PREFIXES

    keys = [f"{prefix}{case_id}" for prefix in GATE_KEY_PREFIXES]
    rows = await db.execute(
        select(WorkItem).where(
            WorkItem.correlation_key.in_(keys),
            WorkItem.status.notin_(list(WORK_ITEM_TERMINAL_STATUSES)),
        )
    )
    return list(rows.scalars().all())


async def withdraw_stale_gates(db: Any, case: Any, events: list[Any], *, now: datetime, pending: Any = None) -> int:
    """Withdraw the waiting validation cards of *case* filed as a launch while no scenario is recorded; how many.

    A card already rewritten to "Scenario missing" and an atomic re-test (#4913) stay. The loop is
    asked to run again, so the gate is filed again with the scenario link once it is recorded, or a
    "Scenario missing" card is filed. The ask is queued on *pending* (``ctem_case_loop.PendingEvents``,
    #5055): the caller commits, then raises it with ``publish_pending``.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_validation_scenario as case_scenario
    from app.services.ctem_mobilize_premise import _cancel_decision_rows

    if missing_scenario(events) is None:
        return 0
    withdrawn = 0
    for item in await _open_gates(db, case.id):
        if is_missing_ask(item.ask) or case_scenario.is_atomic_gate(item.payload):
            continue
        item.status = "cancelled"
        item.needs_human = False
        item.completed_at = now
        item.last_activity_at = now
        item.result = WITHDRAWN_RESULT
        await _cancel_decision_rows(db, item.id, "filed before the scenario existed (#4964)")
        withdrawn += 1
    if withdrawn:
        loop.request_loop(db, pending, case, actor="system", reason=WITHDRAWN_RESULT, history=events, now=now)
    return withdrawn


async def check_case(
    db: Any, case: Any, events: list[Any], *, now: datetime, minutes: int, pending: Any = None
) -> dict[str, int]:
    """The watchdog on one case: the note and the finding once, then the stale cards.

    The caller commits, then raises the events queued on *pending* (#5055).
    """
    from app.services import ctem_case_loop as loop

    counts = {"reported": 0, "withdrawn": 0}
    package = watchdog_due(events, now, timedelta(minutes=minutes))
    if package is not None:
        line = note_text(package, minutes)
        db.add(loop._event(case.id, "system", "note", now, reason=line))
        await _record_finding(db, case, package, line, now)
        counts["reported"] = 1
    counts["withdrawn"] = await withdraw_stale_gates(db, case, events, now=now, pending=pending)
    return counts


async def check(deadline: float, *, now: datetime | None = None) -> dict[str, int]:
    """The background pass over the open cases; commits after each case, then raises its events. Stops at *deadline*."""
    from app.core.config import settings
    from app.core.database import async_session
    from app.models.ctem_case import OPEN_STATES, CtemCase
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases_store as store

    counts = {"cases": 0, "reported": 0, "withdrawn": 0, "errors": 0, "published": 0}
    minutes = int(getattr(settings, "ctem_coverage_scenario_watchdog_minutes", 30) or 0)
    if minutes <= 0:
        return counts
    async with async_session() as db:
        cases = list(
            (
                await db.execute(
                    select(CtemCase)
                    .where(CtemCase.state.in_(OPEN_STATES))
                    .order_by(CtemCase.updated_at.desc())
                    .limit(MAX_CASES_PER_PASS)
                )
            )
            .scalars()
            .all()
        )
        history = await store.events_of(db, [case.id for case in cases])
        for case in cases:
            if time.monotonic() >= deadline:
                break
            events = history.get(case.id, [])
            if missing_scenario(events) is None:
                continue
            counts["cases"] += 1
            pending = loop.PendingEvents()
            try:
                async with db.begin_nested():
                    done = await check_case(
                        db, case, events, now=now or datetime.now(UTC), minutes=minutes, pending=pending
                    )
                await db.commit()
            except Exception:
                counts["errors"] += 1
                logger.warning("CTEM coverage watchdog failed on case %s", case.id, exc_info=True)
                continue
            counts["reported"] += done["reported"]
            counts["withdrawn"] += done["withdrawn"]
            # #5055: the ask to run the loop again is raised once the withdrawal is committed.
            try:
                counts["published"] += await loop.publish_pending(pending)
            except Exception:
                logger.warning("CTEM coverage watchdog events not raised for case %s", case.id, exc_info=True)
    return counts


__all__ = [
    "MISSING_LEAD",
    "MISSING_OPTIONS",
    "MISSING_QUESTION",
    "NOTE_MARK",
    "WITHDRAWN_RESULT",
    "check",
    "check_case",
    "dedupe_key",
    "is_missing_ask",
    "missing_scenario",
    "note_text",
    "scenario_missing_ask",
    "watchdog_due",
    "withdraw_stale_gates",
]
