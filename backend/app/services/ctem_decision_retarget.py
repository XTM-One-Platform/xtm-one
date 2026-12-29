# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the fixed version each open decision was filed for, flagged on a retarget (#3484).

An upgrade case moves to a higher fixed version of the same package when a
second alert names one (#3197: ``ctem_case_loop._open_case_for_family``, and
the recompute's ``add_keys`` in ``ctem_cases_store``). Its open decisions
(``ctem:<what it decides>:<case id>``) carry the target only as free text in
their title, description and options, so after a retarget a person was asked
to upgrade to a version that no longer closes the case, with nothing on the
item saying so.

* :func:`with_filed_for_version`: at the creation of a ``ctem:`` decision, its
  payload records the case's ``fixed_version`` (``filed_for_version``).
* :func:`flag_open_decisions`: at a retarget, every open decision of the case
  filed for another version gets a stamped note naming both versions and what
  to do (cancel it with a note naming its replacement and file it again for the
  new version: a gate's question is never edited in place, #1606), and its
  payload ``stale_target`` is set, so the owning agent and the case page see it.
* :func:`decision_version`: what ``pending_decisions`` answers per decision.
* :func:`stale_retarget`: read where a person answers (#3496): a decision the
  retarget flagged is never applied while the case holds another version,
  on its own card (``work_item.answer_work_item``) or through its group's
  card (``ctem_decision_groups.fan_out``); a grouped decision flagged at the
  retarget leaves its group (``ctem_decision_groups.release_stale_members``).

Never fails the write it rides on: an unreadable case leaves the payload as
given.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

#: The payload key of the case's fixed version when the decision was filed.
FILED_FOR_KEY = "filed_for_version"
#: The payload key set when the case moved to another fixed version after the filing.
STALE_KEY = "stale_target"
#: The payload key of the version the case moved to.
RETARGETED_TO_KEY = "retargeted_to"
#: Every CTEM decision key starts with it.
DECISION_PREFIX = "ctem:"

NOTE = (
    "Case retargeted from {old} to {new}: this decision was filed for {old}, which no longer closes the case. "
    "Its options may name {old}: cancel it with a note naming its replacement and file it again for {new}."
)
#: Why an answer to a flagged decision is recorded and never applied (#3496).
NOT_APPLIED_NOTE = (
    "not applied: the case was retargeted from {old} to {new} after this decision was filed for {old}; "
    "cancel it and file it again for {new}"
)
#: The ``payload.answer`` key set on an answer recorded but not applied for that reason.
NOT_APPLIED_KEY = "not_applied"
#: Its value.
NOT_APPLIED_STALE = "stale_target"

#: The payload key set when a signal joined the case after the decision was filed (#5169).
STALE_EVIDENCE_KEY = "stale_evidence"
#: The payload key of the signal ids that joined after the filing, oldest first.
JOINED_SIGNALS_KEY = "joined_signals"
#: The payload key of the time the newest of them joined (ISO 8601).
JOINED_AT_KEY = "joined_at"
#: The ``payload.answer`` ``not_applied`` value of a close answered on facts a joined signal changed.
NOT_APPLIED_EVIDENCE = "stale_evidence"
JOIN_NOTE = (
    "Signal {signal} joined this case after this decision was filed: its question and options do not count it. "
    "A close answered on it is recorded, not applied; the case runs again to file it anew naming the joined signal."
)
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


def _version(value: object) -> str | None:
    text = value.strip() if isinstance(value, str) else ""
    return text or None


def _case_id(correlation_key: object) -> Any:
    """The case a ``ctem:<x>:<case id>`` key names, from the key alone.

    The key is what the retarget scan selects a decision by, so the filing hook
    and the scan read the same case: a payload ``case_id`` naming another case
    is never followed.
    """
    from app.services.work_item_ctem_case import case_id_of

    key = str(correlation_key or "")
    if not key.startswith(DECISION_PREFIX):
        return None
    return case_id_of(key)


async def with_filed_for_version(db: Any, correlation_key: object, payload: dict[str, Any] | None) -> Any:
    """*payload* with ``filed_for_version`` = the case's fixed version for a ``ctem:`` decision, else as given."""
    given = payload if isinstance(payload, dict) else {}
    if FILED_FOR_KEY in given:
        return payload
    case_id = _case_id(correlation_key)
    if case_id is None:
        return payload
    from app.models.ctem_case import CtemCase

    try:
        case = await db.get(CtemCase, case_id)
    except Exception:  # the item is written whatever the case read answers
        logger.info("CTEM case %s unreadable; decision filed without its version", case_id, exc_info=True)
        return payload
    version = _version(getattr(case, "fixed_version", None)) if case is not None else None
    if version is None:
        return payload
    return {**given, FILED_FOR_KEY: version}


#: The payload key of the threat package a review decision was filed for (#4177).
FILED_FOR_PACKAGE_KEY = "filed_for_package"
#: The decision keys bound to a threat package: the analyst review (``ctem:review:<case id>``).
REVIEW_DECISION_PREFIX = "ctem:review:"


async def with_filed_for_package(db: Any, correlation_key: object, payload: dict[str, Any] | None) -> Any:
    """*payload* with ``filed_for_package`` = the case's threat package for a review decision (#4177).

    The reference (``ctem_case_loop.package_ref``: the Grouping and its draft)
    is the package the person is asked to approve, the one the ``waited`` gate
    of the case is bound to; any other key, or a case with no package yet, is
    returned as given. Never fails the filing.
    """
    given = payload if isinstance(payload, dict) else {}
    if FILED_FOR_PACKAGE_KEY in given or not str(correlation_key or "").startswith(REVIEW_DECISION_PREFIX):
        return payload
    case_id = _case_id(correlation_key)
    if case_id is None:
        return payload
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases_store as store
    from app.services import ctem_cases_view as view_of

    try:
        events = (await store.events_of(db, [case_id])).get(case_id, [])
    except Exception:  # the item is written whatever the case read answers
        logger.info("CTEM case %s unreadable; review filed without its package", case_id, exc_info=True)
        return payload
    ref = loop.package_ref(view_of.threat_package_of(events))
    if ref is None:
        return payload
    return {**given, FILED_FOR_PACKAGE_KEY: ref}


async def open_decisions(db: Any, case_id: str) -> list[Any]:
    """The open decisions keyed ``ctem:<x>:<case id>`` of *case_id*.

    A decision is ``needs_human`` or a grouped decision waiting on its group's
    card (#2451): the predicate of ``ctem_gate_order.open_gate_item_keys``. The
    case loop's own item (``ctem:f1:case:<case id>``) is no decision and is never
    read. The read runs in a savepoint, so a failure rolls back only itself.
    """
    from sqlalchemy import or_

    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_decision_groups import GROUPED_REASON_LEAD

    async with db.begin_nested():
        rows = await db.execute(
            select(WorkItem).where(
                or_(WorkItem.needs_human.is_(True), WorkItem.blocked_reason.like(f"{GROUPED_REASON_LEAD}%")),
                WorkItem.correlation_key.like(DECISION_PREFIX + "%" + case_id),
                WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            )
        )
        return list(rows.scalars())


async def flag_open_decisions(db: Any, case: Any, *, old: str | None, new: str | None, now: datetime) -> list[Any]:
    """Note and mark stale every open decision of *case* filed for a version other than *new*; answers them.

    A decision records the version it was filed for (``filed_for_version``);
    one filed before #3484 counts as filed for *old*. Nothing is written when
    *new* is empty or a decision was filed for *new* or for no version.
    """
    target = _version(new)
    if target is None:
        return []
    from app.services.work_item import stamped_note

    case_id = str(case.id)
    try:
        found = await open_decisions(db, case_id)
    except SQLAlchemyError:
        # The retarget commits whatever the work-item read answers; a decision left unflagged
        # still reads stale on the case (decision_version: filed for a version the case no longer holds).
        logger.warning("CTEM case %s: open decisions unreadable at retarget; none flagged", case_id, exc_info=True)
        return []
    flagged: list[Any] = []
    for item in found:
        key = getattr(item, "correlation_key", None)
        payload = dict(getattr(item, "payload", None) or {})
        if str(_case_id(key) or "") != case_id:
            continue
        filed = _version(payload.get(FILED_FOR_KEY)) or _version(old)
        if filed is None or filed == target or payload.get(RETARGETED_TO_KEY) == target:
            continue
        item.payload = {**payload, FILED_FOR_KEY: filed, STALE_KEY: True, RETARGETED_TO_KEY: target}
        note = stamped_note(NOTE.format(old=filed, new=target), now)
        item.description = f"{note}\n\n{item.description}" if item.description else note
        item.last_activity_at = now
        flagged.append(item)
    if flagged:
        from app.services.ctem_decision_groups import release_stale_members

        try:
            # A flagged decision waiting on a group card leaves it (#3496): the group's answer never reaches it.
            # It runs under its own savepoint: a database error there never poisons the retarget's transaction.
            await release_stale_members(db, flagged, now=now)
        except SQLAlchemyError:
            # The answer paths still refuse it (stale_retarget); the next retarget or prune retries nothing.
            logger.warning("CTEM case %s: stale grouped decisions not released", case_id, exc_info=True)
    return flagged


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
    if not isinstance(payload, dict) or not payload.get(STALE_KEY):
        return None
    filed = _version(payload.get(FILED_FOR_KEY))
    current = _version(payload.get(RETARGETED_TO_KEY))
    case_id = _case_id(getattr(item, "correlation_key", None))
    if case_id is not None and hasattr(db, "get"):
        from app.models.ctem_case import CtemCase

        try:
            case = await db.get(CtemCase, case_id)
        except Exception:  # the flag stands: never apply on an unreadable case
            logger.info("CTEM case %s unreadable; stale decision kept stale", case_id, exc_info=True)
            case = None
        if case is not None:
            current = _version(getattr(case, "fixed_version", None)) or current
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
    filed = _version(data.get(FILED_FOR_KEY))
    current = _version(fixed_version)
    joined = joined_signals(data)
    stale = bool(data.get(STALE_KEY)) or (filed is not None and current is not None and filed != current)
    out: dict[str, Any] = {FILED_FOR_KEY: filed, "stale": stale or bool(joined)}
    if joined:
        out[STALE_EVIDENCE_KEY] = True
        out[JOINED_SIGNALS_KEY] = joined
    return out


def joined_signals(payload: object) -> list[str]:
    """The signal ids that joined the case after the decision of *payload* was filed (#5169), ``[]`` when none. Pure."""
    data = payload if isinstance(payload, dict) else {}
    if not data.get(STALE_EVIDENCE_KEY):
        return []
    raw = data.get(JOINED_SIGNALS_KEY)
    return [str(s) for s in raw if str(s).strip()] if isinstance(raw, list) else []


def held_answer(payload: object) -> dict[str, Any] | None:
    """The answer *payload* records without applying it (#6580), for the surfaces that draw its card; else ``None``. Pure.

    ``{reason, label, answered_by, answered_at, joined}``: why it is held (the ``not_applied`` value), the
    option's label or the typed words, who and when, and how many signals joined the case after the filing.
    """
    answer = payload.get("answer") if isinstance(payload, dict) else None
    if not isinstance(answer, dict) or not answer.get(NOT_APPLIED_KEY) or not answer.get("answered_at"):
        return None
    return {
        "reason": str(answer[NOT_APPLIED_KEY]),
        "label": answer.get("label") or answer.get("text") or None,
        "answered_by": answer.get("answered_by") or None,
        "answered_at": str(answer["answered_at"]),
        "joined": len(joined_signals(payload)),
    }


def closes_on_answer(option: object) -> bool:
    """Whether an answer with *option* (key or label) closes the case: not relevant, accept risk, resolve (#5169). Pure."""
    import re

    text = re.sub(r"[\s_-]+", " ", str(option or "").strip().casefold())
    return bool(text) and text.startswith(_CLOSE_LEADS)


def stale_evidence_close(item: Any, *options: object) -> list[str] | None:
    """The joined signal ids when an answer (any of its *options*: key, label, text) closes the case and *item* was
    filed before they joined, else ``None``. Pure."""
    joined = joined_signals(getattr(item, "payload", None))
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


def _created_before(item: Any, at: datetime) -> bool:
    created = getattr(item, "created_at", None)
    if not isinstance(created, datetime):
        return True  # no filing time known: the join may postdate it, so it is flagged
    created = created if created.tzinfo is not None else created.replace(tzinfo=at.tzinfo)
    return created <= at


async def flag_on_join(db: Any, case: Any, *, signal_id: str, now: datetime) -> list[Any]:
    """Note and mark ``stale_evidence`` every open decision of *case* filed before *signal_id* joined it (#5169).

    The retarget's flag (#3484) for the other way a case's facts move under a
    waiting decision: a confirmed signal joining the case. Only a case waiting
    on a person (``waiting_decision``), or analysed again while its decision is still
    open (``analyzing``, #6580: a held close moved it there), is read; a decision already
    naming the signal is left as it is. Never fails the join: an unreadable list flags none.
    """
    if getattr(case, "state", None) not in ("waiting_decision", "analyzing") or not str(signal_id or "").strip():
        return []
    from app.services.work_item import stamped_note

    case_id = str(case.id)
    try:
        found = await open_decisions(db, case_id)
    except Exception:  # the join commits whatever the work-item read answers
        logger.warning("CTEM case %s: open decisions unreadable at signal join; none flagged", case_id, exc_info=True)
        return []
    flagged: list[Any] = []
    for item in found:
        if str(_case_id(getattr(item, "correlation_key", None)) or "") != case_id or not _created_before(item, now):
            continue
        payload = dict(getattr(item, "payload", None) or {})
        joined = joined_signals(payload)
        if signal_id in joined:
            continue
        item.payload = {
            **payload,
            STALE_EVIDENCE_KEY: True,
            JOINED_SIGNALS_KEY: [*joined, signal_id],
            JOINED_AT_KEY: now.isoformat(),
        }
        note = stamped_note(JOIN_NOTE.format(signal=signal_id), now)
        item.description = f"{note}\n\n{item.description}" if item.description else note
        item.last_activity_at = now
        flagged.append(item)
    return flagged


async def request_recheck(
    db: Any, case: Any, events: Any, *, signals: list[str], decisions: list[Any], now: datetime
) -> bool:
    """Ask the loop of *case* to run again since *signals* outdated its open *decisions* (#6580); whether asked.

    What a retarget does with ``queue_retargeted`` (#3882), for a join: no state moves (a second join of the
    burst still flags the decision), and joins within ``ctem_case_loop.JOIN_BURST_WINDOW`` of a request ask
    once. The caller publishes *events* after its commit. Never fails the join it rides on: the stall sweep
    raises a case left with an outdated decision (``ctem_case_stall``).
    """
    from app.services import ctem_case_loop as case_loop
    from app.services import ctem_cases_store as store

    if getattr(case, "demo", False):
        return False
    try:
        async with db.begin_nested():
            await case_loop.locked_case(db, case.id)
            history = (await store.events_of(db, [case.id])).get(case.id, [])
            ids = ", ".join(str(getattr(item, "id", "")) for item in decisions)
            return case_loop.request_loop(
                db,
                events,
                case,
                actor="system",
                reason=(
                    f"signal(s) {', '.join(signals)} joined after decision(s) {ids} were filed: re-score the case on "
                    "every joined signal first, then cancel each decision the new facts change and file it again "
                    "naming them"
                ),
                history=list(history),
                now=now,
                window=case_loop.JOIN_BURST_WINDOW,
            )
    except Exception:
        logger.warning("CTEM case %s: re-check at a signal join not requested", case.id, exc_info=True)
        return False


async def flag_joined_during_run(item_id: str, correlation_key: object) -> list[str]:
    """Flag a decision just filed when signals joined its case during the run that filed it (#6580); their ids.

    The run read the case before those signals: the new decision does not count them, and the join could not
    flag a decision that did not exist yet. A signal the decision names is counted. The loop is asked to run
    again unless it was asked since the last of them joined. Reads and writes in its own session, opened only
    for a key that names a case; never raises.
    """
    case_id = _case_id(correlation_key)
    if case_id is None:
        return []
    from app.core.database import async_session
    from app.models.assignment import AssignmentRun
    from app.models.ctem_case import CtemCase
    from app.models.work_item import WorkItem
    from app.services import ctem_case_loop as case_loop
    from app.services import ctem_cases as rules
    from app.services import ctem_cases_store as store
    from app.services.ctem.signals import case_link

    try:
        async with async_session() as db:
            item = await db.get(WorkItem, uuid.UUID(str(item_id)))
            if item is None:
                return []
            run = await db.get(AssignmentRun, item.origin_run_id) if item.origin_run_id else None
            started = getattr(run, "started_at", None)
            if started is None or not any(d.id == item.id for d in await open_decisions(db, str(case_id))):
                return []
            history = list((await store.events_of(db, [case_id])).get(case_id, []))
            told = f"{item.description or ''} {item.payload or {}} {item.ask or {}}"
            late = [
                (at, str(e.issue).partition(":")[2])
                for e in history
                if case_link.signal_joined(e) and str(e.issue or "").startswith("signal:")
                if (at := rules.as_utc(e.at)) is not None and at > started
            ]
            late = [(at, signal) for at, signal in late if signal not in told]
            case = await db.get(CtemCase, case_id) if late else None
            if case is None:
                return []
            now = datetime.now(UTC)
            flagged = [d for _, signal in late for d in await flag_on_join(db, case, signal_id=signal, now=now)]
            signals = [signal for _, signal in late]
            events = case_loop.PendingEvents()
            newest = max(at for at, _ in late)
            asked = any(e.kind == case_loop.LOOP_REQUESTED and (rules.as_utc(e.at) or newest) > newest for e in history)
            if flagged and not asked:
                await request_recheck(db, case, events, signals=signals, decisions=[item], now=now)
            await db.commit()
        await case_loop.publish_pending(events)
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
    answered events (``ctem_case_loop.publish_pending``). ``None`` when the case
    is unreadable, closed or a demo.
    """
    from app.models.ctem_case import OPEN_STATES
    from app.services import ctem_case_loop as case_loop
    from app.services import ctem_case_status as case_status
    from app.services import ctem_cases_store as store

    case_id = _case_id(getattr(item, "correlation_key", None))
    if case_id is None:
        return None
    try:
        case = await case_loop.locked_case(db, case_id)
    except Exception:  # the answer is recorded whatever the case read answers
        logger.warning("CTEM case %s unreadable; stale close recorded without a re-run", case_id, exc_info=True)
        return None
    if case is None or case.state not in OPEN_STATES or getattr(case, "demo", False):
        return None
    events = case_loop.PendingEvents()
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
    history = (await store.events_of(db, [case.id])).get(case.id, [])
    case_loop.request_loop(db, events, case, actor=actor, reason=reason, history=list(history), now=now)
    return events


__all__ = [
    "FILED_FOR_KEY",
    "FILED_FOR_PACKAGE_KEY",
    "JOINED_AT_KEY",
    "JOINED_SIGNALS_KEY",
    "NOTE",
    "NOT_APPLIED_EVIDENCE",
    "NOT_APPLIED_KEY",
    "NOT_APPLIED_NOTE",
    "NOT_APPLIED_STALE",
    "RETARGETED_TO_KEY",
    "STALE_EVIDENCE_KEY",
    "STALE_KEY",
    "closes_on_answer",
    "decision_version",
    "flag_joined_during_run",
    "flag_on_join",
    "flag_open_decisions",
    "held_answer",
    "join_not_applied_note",
    "joined_signals",
    "not_applied_note",
    "open_decisions",
    "request_recheck",
    "rerun_for_joined_signals",
    "stale_evidence_close",
    "stale_retarget",
    "with_filed_for_package",
    "with_filed_for_version",
]
