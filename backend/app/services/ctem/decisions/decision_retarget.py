# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the fixed version each open decision was filed for, flagged on a retarget (#3484).

An upgrade case moves to a higher fixed version of the same package when a
second alert names one (#3197: ``case_open._open_case_for_family``, and
the recompute's ``add_keys`` in ``ctem_cases_store``). Its open decisions
(``ctem:<what it decides>:<case id>``) carry the target only as free text in
their title, description and options, so after a retarget a person was asked
to upgrade to a version that no longer closes the case, with nothing on the
item saying so.

* :func:`with_filed_for_version`: at the creation of a ``ctem:`` decision, its
  payload records the case's ``fixed_version`` (``filed_for_version``).
* :func:`~app.services.ctem.cases.decision_recheck.flag_open_decisions`: at a retarget, every open decision of the case
  filed for another version gets a stamped note naming both versions and what
  to do (cancel it with a note naming its replacement and file it again for the
  new version: a gate's question is never edited in place, #1606), and its
  payload ``stale_target`` is set, so the owning agent and the case page see it.
* :func:`decision_version`: what ``pending_decisions`` answers per decision.
* :func:`stale_retarget`: read where a person answers (#3496): a decision the
  retarget flagged is never applied while the case holds another version,
  on its own card (``work_item.answer_work_item``) or through its group's
  card (``decision_groups.fan_out``); a grouped decision flagged at the
  retarget leaves its group (``decision_group_cards.release_stale_members``).

Never fails the write it rides on: an unreadable case leaves the payload as
given.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from app.services.ctem.cases import (
    case_facts,
    case_publish,
    case_status,
    decision_notes,
    decision_recheck,
    threat_package,
)
from app.services.ctem.core import clock
from app.services.ctem.scoping import (
    case_history,
    join_facts,
    loop_requests,
    open_cases,
    pending_events,
    stale_decisions,
)
from app.services.ctem.signals import case_link

logger = logging.getLogger(__name__)


#: Why an answer to a flagged decision is recorded and never applied (#3496).
NOT_APPLIED_NOTE = (
    "not applied: the case was retargeted from {old} to {new} after this decision was filed for {old}; "
    "cancel it and file it again for {new}"
)
#: Its value.
NOT_APPLIED_STALE = "stale_target"

#: The ``payload.answer`` ``not_applied`` value of a close answered on facts a joined signal changed.
NOT_APPLIED_EVIDENCE = "stale_evidence"
JOIN_NOT_APPLIED_NOTE = (
    "not applied: signal(s) {signals} joined the case after this decision was filed; the case is analysed again. "
    "A not-relevant close then applies when nothing changed, else the decision is filed anew naming them"
)
#: The words a close option starts with, as a person reads its key or label (#5169).
_CLOSE_LEADS: tuple[str, ...] = (
    "reject and close",
    "close",
    "not relevant",
    "mark not relevant",
    "accept risk",
    "accept the risk",
    "resolve",
)


async def with_filed_for_version(db: Any, correlation_key: object, payload: dict[str, Any] | None) -> Any:
    """*payload* with ``filed_for_version`` = the case's fixed version for a ``ctem:`` decision, else as given."""
    given = payload if isinstance(payload, dict) else {}
    if decision_notes.FILED_FOR_KEY in given:
        return payload
    case_id = stale_decisions.case_id_of_key(correlation_key)
    if case_id is None:
        return payload
    from app.models.ctem_case import CtemCase

    try:
        case = await db.get(CtemCase, case_id)
    except Exception:  # the item is written whatever the case read answers
        logger.info("CTEM case %s unreadable; decision filed without its version", case_id, exc_info=True)
        return payload
    version = decision_recheck.version_text(getattr(case, "fixed_version", None)) if case is not None else None
    if version is None:
        return payload
    return {**given, decision_notes.FILED_FOR_KEY: version}


#: The payload key of the threat package a review decision was filed for (#4177).
FILED_FOR_PACKAGE_KEY = "filed_for_package"
#: The decision keys bound to a threat package: the analyst review (``ctem:review:<case id>``).
REVIEW_DECISION_PREFIX = "ctem:review:"


async def with_filed_for_package(db: Any, correlation_key: object, payload: dict[str, Any] | None) -> Any:
    """*payload* with ``filed_for_package`` = the case's threat package for a review decision (#4177).

    The reference (``threat_package.package_ref``: the Grouping and its draft)
    is the package the person is asked to approve, the one the ``waited`` gate
    of the case is bound to; any other key, or a case with no package yet, is
    returned as given. Never fails the filing.
    """
    given = payload if isinstance(payload, dict) else {}
    if FILED_FOR_PACKAGE_KEY in given or not str(correlation_key or "").startswith(REVIEW_DECISION_PREFIX):
        return payload
    case_id = stale_decisions.case_id_of_key(correlation_key)
    if case_id is None:
        return payload
    try:
        events = (await case_history.events_of(db, [case_id])).get(case_id, [])
    except Exception:  # the item is written whatever the case read answers
        logger.info("CTEM case %s unreadable; review filed without its package", case_id, exc_info=True)
        return payload
    ref = threat_package.package_ref(case_facts.threat_package_of(events))
    if ref is None:
        return payload
    return {**given, FILED_FOR_PACKAGE_KEY: ref}


async def stale_retarget(db: Any, item: Any) -> tuple[str, str] | None:
    """``(filed version, case version)`` when *item* is a decision the retarget flagged, else ``None``.

    Read where a person answers (#3496). Only a payload with ``stale_target``
    is read further, so any other item costs no query. The case's live
    ``fixed_version`` is the reference: a case moved back to the version the
    decision was filed for makes it current again. An unreadable case falls
    back to the ``retargeted_to`` the flag recorded, so the answer is not
    applied on a doubt.
    """
    payload = getattr(item, "payload", None)
    if not isinstance(payload, dict) or not payload.get(decision_recheck.STALE_KEY):
        return None
    filed = decision_recheck.version_text(payload.get(decision_notes.FILED_FOR_KEY))
    current = decision_recheck.version_text(payload.get(decision_notes.RETARGETED_TO_KEY))
    case_id = stale_decisions.case_id_of_key(getattr(item, "correlation_key", None))
    if case_id is not None and hasattr(db, "get"):
        from app.models.ctem_case import CtemCase

        try:
            case = await db.get(CtemCase, case_id)
        except Exception:  # the flag stands: never apply on an unreadable case
            logger.info("CTEM case %s unreadable; stale decision kept stale", case_id, exc_info=True)
            case = None
        if case is not None:
            current = decision_recheck.version_text(getattr(case, "fixed_version", None)) or current
    if current is None or current == filed:
        return None
    return filed or "an earlier version", current


def not_applied_note(filed: str, current: str) -> str:
    """The words an answer to a flagged decision is recorded with (pure)."""
    return NOT_APPLIED_NOTE.format(old=filed, new=current)


def decision_version(payload: object, fixed_version: object = None) -> dict[str, Any]:
    """``{filed_for_version, stale}`` of a decision's *payload* against the case's *fixed_version*. Pure.

    Stale when the retarget flagged it, when it was filed for a version the
    case no longer holds, or when a signal joined the case after it was filed
    (#5169): then ``stale_evidence`` and ``joined_signals`` are served too.
    """
    data = payload if isinstance(payload, dict) else {}
    filed = decision_recheck.version_text(data.get(decision_notes.FILED_FOR_KEY))
    current = decision_recheck.version_text(fixed_version)
    joined = stale_decisions.joined_signals(data)
    stale = bool(data.get(decision_recheck.STALE_KEY)) or (
        filed is not None and current is not None and filed != current
    )
    out: dict[str, Any] = {decision_notes.FILED_FOR_KEY: filed, "stale": stale or bool(joined)}
    if joined:
        out[stale_decisions.STALE_EVIDENCE_KEY] = True
        out[stale_decisions.JOINED_SIGNALS_KEY] = joined
    return out


def held_answer(payload: object, *, ai_off: bool = False) -> dict[str, Any] | None:
    """The answer *payload* records without applying it (#6580), for the surfaces that draw its card; else ``None``. Pure.

    ``{reason, label, answered_by, answered_at, joined, ai_off}``: why it is held (the ``not_applied`` value), the
    option's label or the typed words, who and when, how many signals joined the case after the filing, and
    whether no agent may run to settle it now (*ai_off*, #7417).
    """
    answer = payload.get("answer") if isinstance(payload, dict) else None
    if (
        not isinstance(answer, dict)
        or not answer.get(decision_recheck.NOT_APPLIED_KEY)
        or not answer.get("answered_at")
    ):
        return None
    return {
        "reason": str(answer[decision_recheck.NOT_APPLIED_KEY]),
        "label": answer.get("label") or answer.get("text") or None,
        "answered_by": answer.get("answered_by") or None,
        "answered_at": str(answer["answered_at"]),
        "joined": len(stale_decisions.joined_signals(payload)),
        "ai_off": ai_off,
    }


def closes_on_answer(option: object) -> bool:
    """Whether an answer with *option* (key or label) closes the case: not relevant, accept risk, resolve (#5169). Pure."""
    import re

    text = re.sub(r"[\s_-]+", " ", str(option or "").strip().casefold())
    return bool(text) and text.startswith(_CLOSE_LEADS)


def stale_evidence_close(item: Any, *options: object) -> list[str] | None:
    """The joined signal ids when an answer (any of its *options*: key, label, text) closes the case and *item* was
    filed before they joined, else ``None``. Pure."""
    joined = stale_decisions.joined_signals(getattr(item, "payload", None))
    if not joined or not any(closes_on_answer(o) for o in options):
        return None
    return joined


def stale_evidence_answer(item: Any, key: str, label: str | None, words: str | None) -> list[str] | None:
    """``stale_evidence_close`` on an answer: the chosen option (*key*, *label*) decides; the typed *words* are read
    only when no option was chosen, so a note such as "Resolve after the patch ships" never turns an approve into
    a close. Pure."""
    if key:
        return stale_evidence_close(item, key, label)
    return stale_evidence_close(item, words)


def join_not_applied_note(signals: list[str]) -> str:
    """The words a close answered on a decision a joined signal outdated is recorded with (pure)."""
    return JOIN_NOT_APPLIED_NOTE.format(signals=", ".join(signals))


async def _with_new_facts(db: Any, case: Any, late: list[tuple[Any, str]]) -> list[tuple[Any, str]]:
    """The signals of *late* that bring *case* a fact its earlier members did not carry (#7328); one unread is kept."""
    from app.models.ctem_signal import CtemSignal

    beside = {signal for _, signal in late}
    kept = []
    for at, signal_id in late:
        signal = await db.get(CtemSignal, uuid.UUID(signal_id))
        if signal is None or await join_facts.brings_new_fact(db, signal, case, beside=beside):
            kept.append((at, signal_id))
    return kept


async def flag_joined_during_run(item_id: str, correlation_key: object) -> list[str]:
    """Flag a decision just filed when signals joined its case during the run that filed it (#6580); their ids.

    The run read the case before those signals: the new decision does not count them, and the join could not
    flag a decision that did not exist yet. A signal the decision names is counted. The loop is asked to run
    again unless it was asked since the last of them joined. Reads and writes in its own session, opened only
    for a key that names a case; never raises.
    """
    case_id = stale_decisions.case_id_of_key(correlation_key)
    if case_id is None:
        return []
    from app.core.database import async_session
    from app.models.assignment import AssignmentRun
    from app.models.ctem_case import CtemCase
    from app.models.work_item import WorkItem

    try:
        async with async_session() as db:
            item = await db.get(WorkItem, uuid.UUID(str(item_id)))
            if item is None:
                return []
            run = await db.get(AssignmentRun, item.origin_run_id) if item.origin_run_id else None
            started = getattr(run, "started_at", None)
            if started is None or not any(
                d.id == item.id for d in await stale_decisions.open_decisions(db, str(case_id))
            ):
                return []
            history = list((await case_history.events_of(db, [case_id])).get(case_id, []))
            told = f"{item.description or ''} {item.payload or {}} {item.ask or {}}"
            late = [
                (at, str(e.issue).partition(":")[2])
                for e in history
                if case_link.signal_joined(e) and str(e.issue or "").startswith("signal:")
                if (at := clock.as_utc(e.at)) is not None and at > started
            ]
            late = [(at, signal) for at, signal in late if signal not in told]
            case = await db.get(CtemCase, case_id) if late else None
            if case is None:
                return []
            late = await _with_new_facts(db, case, late)
            if not late:
                return []
            now = datetime.now(UTC)
            flagged = [
                d for _, signal in late for d in await stale_decisions.flag_on_join(db, case, signal_id=signal, now=now)
            ]
            signals = [signal for _, signal in late]
            events = pending_events.PendingEvents()
            newest = max(at for at, _ in late)
            asked = any(
                e.kind == loop_requests.LOOP_REQUESTED and (clock.as_utc(e.at) or newest) > newest for e in history
            )
            if flagged and not asked:
                await stale_decisions.request_recheck(db, case, events, signals=signals, decisions=[item], now=now)
            await db.commit()
        await case_publish.publish_pending(events)
        return signals if flagged else []
    except Exception:
        # The decision is filed whatever this read answers; the stall sweep covers a flagged one.
        logger.warning("CTEM decision %s: signals joined during its run not read", item_id, exc_info=True)
        return []


async def rerun_for_joined_signals(db: Any, item: Any, *, signals: list[str], actor: str, now: datetime) -> Any:
    """Put the case of *item* back to ``analyzing`` and ask its loop to run again (#5169); the events to publish.

    A close answered on a decision a joined signal outdated is not applied: the
    case goes back to analysis and the loop's run (``ctem_case.rescope_requested``,
    as ``request_loop`` raises it) re-scores the case and files the decision
    anew naming the joined signals. The caller commits, then publishes the
    answered events (``case_publish.publish_pending``). ``None`` when the case
    is unreadable, closed or a demo.
    """
    from app.models.ctem_case import OPEN_STATES

    case_id = stale_decisions.case_id_of_key(getattr(item, "correlation_key", None))
    if case_id is None:
        return None
    try:
        case = await open_cases.locked_case(db, case_id)
    except Exception:  # the answer is recorded whatever the case read answers
        logger.warning("CTEM case %s unreadable; stale close recorded without a re-run", case_id, exc_info=True)
        return None
    if case is None or case.state not in OPEN_STATES or getattr(case, "demo", False):
        return None
    events = pending_events.PendingEvents()
    reason = (
        f"close answered on decision {getattr(item, 'id', '')} filed before signal(s) {', '.join(signals)} joined: "
        "re-score the case on the joined signal(s) first; when the platform then applies the answer, file nothing, "
        "else cancel that decision and file it again naming them"
    )
    if case.state == "waiting_decision":
        moved = case_status.move(case, "analyzing", now, actor=actor, reason=reason)
        if moved is not None:
            db.add(moved)
            events.frame(case, "state", now)
    history = (await case_history.events_of(db, [case.id])).get(case.id, [])
    loop_requests.request_loop(db, events, case, actor=actor, reason=reason, history=list(history), now=now)
    return events


__all__ = [
    "FILED_FOR_PACKAGE_KEY",
    "NOT_APPLIED_EVIDENCE",
    "NOT_APPLIED_NOTE",
    "NOT_APPLIED_STALE",
    "closes_on_answer",
    "decision_version",
    "flag_joined_during_run",
    "held_answer",
    "join_not_applied_note",
    "not_applied_note",
    "rerun_for_joined_signals",
    "stale_evidence_close",
    "stale_retarget",
    "with_filed_for_package",
    "with_filed_for_version",
]
