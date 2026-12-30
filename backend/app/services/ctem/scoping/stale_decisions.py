# SPDX-License-Identifier: Apache-2.0

"""The open decisions a joined signal makes stale."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select

from app.services.ctem.scoping import case_history, commit_events, loop_requests, open_cases

logger = logging.getLogger(__name__)


#: The blocked reason of a case's item waiting on its group (read by the stall sweep and the case page).
GROUPED_REASON_LEAD = "Grouped into "


#: Every CTEM decision key starts with it.
DECISION_PREFIX = "ctem:"


#: The payload key set when a signal joined the case after the decision was filed (#5169).
STALE_EVIDENCE_KEY = "stale_evidence"


#: The payload key of the signal ids that joined after the filing, oldest first.
JOINED_SIGNALS_KEY = "joined_signals"


#: The payload key of the time the newest of them joined (ISO 8601).
JOINED_AT_KEY = "joined_at"


#: The case states whose open decisions a joining signal is read against.
FLAGGED_STATES: tuple[str, ...] = ("waiting_decision", "analyzing")


JOIN_NOTE = (
    "Signal {signal} joined this case after this decision was filed: its question and options do not count it. "
    "A close answered on it is recorded, not applied; the case runs again to file it anew naming the joined signal."
)


def case_id_of_key(correlation_key: object) -> Any:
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


async def open_decisions(db: Any, case_id: str) -> list[Any]:
    """The open decisions keyed ``ctem:<x>:<case id>`` of *case_id*.

    A decision is ``needs_human`` or a grouped decision waiting on its group's
    card (#2451): the predicate of ``open_gates.open_gate_item_keys``. The
    case loop's own item (``ctem:f1:case:<case id>``) is no decision and is never
    read. The read runs in a savepoint, so a failure rolls back only itself.
    """
    from sqlalchemy import or_

    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    async with db.begin_nested():
        rows = await db.execute(
            select(WorkItem).where(
                or_(WorkItem.needs_human.is_(True), WorkItem.blocked_reason.like(f"{GROUPED_REASON_LEAD}%")),
                WorkItem.correlation_key.like(DECISION_PREFIX + "%" + case_id),
                WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            )
        )
        return list(rows.scalars())


def joined_signals(payload: object) -> list[str]:
    """The signal ids that joined the case after the decision of *payload* was filed (#5169), ``[]`` when none. Pure."""
    data = payload if isinstance(payload, dict) else {}
    if not data.get(STALE_EVIDENCE_KEY):
        return []
    raw = data.get(JOINED_SIGNALS_KEY)
    return [str(s) for s in raw if str(s).strip()] if isinstance(raw, list) else []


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
    if getattr(case, "state", None) not in FLAGGED_STATES or not str(signal_id or "").strip():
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
        if str(case_id_of_key(getattr(item, "correlation_key", None)) or "") != case_id or not _created_before(
            item, now
        ):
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
    burst still flags the decision), and joins within ``loop_requests.JOIN_BURST_WINDOW`` of a request ask
    once. The caller publishes *events* after its commit; without them (a background pass, the scope gate at a
    recording) the request is raised when the transaction commits (``commit_events.on_commit``). Never fails
    the join it rides on: the stall sweep raises a case left with an outdated decision (``ctem_case_stall``).
    """
    if getattr(case, "demo", False):
        return False
    try:
        async with db.begin_nested():
            await open_cases.locked_case(db, case.id)
            history = (await case_history.events_of(db, [case.id])).get(case.id, [])
            ids = ", ".join(str(getattr(item, "id", "")) for item in decisions)
            return loop_requests.request_loop(
                db,
                events if events is not None else commit_events.on_commit(db),
                case,
                actor="system",
                reason=(
                    f"signal(s) {', '.join(signals)} joined after decision(s) {ids} were filed: re-score the case on "
                    "every joined signal first, then cancel each decision the new facts change and file it again "
                    "naming them"
                ),
                history=list(history),
                now=now,
                window=loop_requests.JOIN_BURST_WINDOW,
            )
    except Exception:
        logger.warning("CTEM case %s: re-check at a signal join not requested", case.id, exc_info=True)
        return False
