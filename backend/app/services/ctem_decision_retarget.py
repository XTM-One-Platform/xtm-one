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
from datetime import datetime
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

    Stale when the retarget flagged it, or when it was filed for a version the
    case no longer holds.
    """
    data = payload if isinstance(payload, dict) else {}
    filed = _version(data.get(FILED_FOR_KEY))
    current = _version(fixed_version)
    stale = bool(data.get(STALE_KEY)) or (filed is not None and current is not None and filed != current)
    return {FILED_FOR_KEY: filed, "stale": stale}


__all__ = [
    "FILED_FOR_KEY",
    "FILED_FOR_PACKAGE_KEY",
    "NOTE",
    "NOT_APPLIED_KEY",
    "NOT_APPLIED_NOTE",
    "NOT_APPLIED_STALE",
    "RETARGETED_TO_KEY",
    "STALE_KEY",
    "decision_version",
    "flag_open_decisions",
    "not_applied_note",
    "open_decisions",
    "stale_retarget",
    "with_filed_for_package",
    "with_filed_for_version",
]
