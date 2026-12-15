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

"""Whether anything will apply a person's answer to a decision item, and its replay (#3127).

``answer_work_item`` hands the item back to its owner agent: the owner's
"Gate answered" listener (a ``platform_event`` assignment hearing the answered
``work_item.status_changed``) or its work-item inbox applies it. When neither
is enabled (a fleet after a factory reset, a listener switched off) the answer
used to be recorded and never applied, silently: the event was published to
nobody and is never replayed.

Three halves, one module:

* :func:`has_answer_consumer` reads, at answer time, whether an enabled
  consumer of the owner takes this item; the answer is then stamped
  ``payload.answer.unapplied`` and the caller warns the person.
* :func:`schedule_replay_after_commit`, called by ``resume_assignment`` (Enable
  fleet, Resume, the assignment toggle), re-publishes the answered transition
  of the owner's open, unclaimed, unapplied answers once the resume commits,
  exactly once per item: the flag is cleared under the row lock before the
  event leaves.
* :func:`unapplied_answer` is the read the fleet health finding
  ``answered_decision_unapplied`` uses; :func:`waiting_answer` and
  :func:`items_with_runs_in_flight` tell it an answer a consumer takes but has
  not reached yet (``answered_decision_queued``, #5416).

The flag is written at every answer (#5416): ``unapplied`` true when nothing
was there to apply it, false when a consumer was. An answer without the flag
is never read as unapplied.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.core.utils import format_exception_message
from sqlalchemy import select

logger = logging.getLogger(__name__)

#: The ``payload.answer`` flag of an answer nothing was there to apply.
UNAPPLIED_KEY = "unapplied"
#: When a replay re-published it (ISO-8601); a replayed answer is never replayed again.
REPLAYED_AT_KEY = "replayed_at"
#: The event a "Gate answered" listener hears.
ANSWERED_EVENT = "work_item.status_changed"
#: The trigger types that consume an owner's reopened item.
CONSUMER_TRIGGER_TYPES = ("work_item", "platform_event")
#: Open items of one owner read per replay.
REPLAY_SCAN = 200

_SESSION_KEY = "work_item_answer_replay_agents"


def answered_event_payload(item: Any, *, previous_status: str | None) -> dict[str, Any]:
    """The payload of the answered ``work_item.status_changed`` *item* raises (status already set)."""
    from app.services import platform_events

    data = platform_events.work_item_data(item, previous_status=previous_status)
    data["answered"] = True
    return data


def _listener_takes(config: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    from app.services import platform_events
    from app.services.integration_event_filters import payload_filter_reason

    if ANSWERED_EVENT not in platform_events.event_names(config):
        return False
    if platform_events.watch_fired(config) or platform_events.expired(config):
        return False
    raw = config.get("filter")
    return payload_filter_reason(payload, raw if isinstance(raw, dict) else {}) is None


def _same_agent(left: Any, right: Any) -> bool:
    try:
        return uuid.UUID(str(left)) == uuid.UUID(str(right))
    except (TypeError, ValueError):
        return False


async def _an_inbox_takes(db: Any, item: Any, owner: Any) -> bool:
    """Whether an enabled inbox draining *owner*'s queue takes *item*.

    The inbox's own pickup rule (``work_item.accepted_by_inbox``: owner,
    scheduled items excluded, company-managed tier, correlation prefix,
    priority floor, the inbox user's and the run's writable tiers), over both
    kinds of inbox, assignment and flow, and a dedicated dispatcher draining
    another agent's queue included: the same rule the dispatch applies.
    """
    from app.services.flow_triggers import load_flow_work_item_inboxes
    from app.services.work_item import (accepted_by_inbox,
                                        load_assignment_inboxes)

    item_id = getattr(item, "id", None)
    if item_id is None:
        return False
    for inbox in [*await load_assignment_inboxes(db), *await load_flow_work_item_inboxes(db)]:
        if not _same_agent(inbox.owner_agent_id, owner):
            continue
        if item_id in await accepted_by_inbox(db, inbox, [item_id]):
            return True
    return False


async def inbox_takes_item(db: Any, item: Any) -> bool:
    """Whether an enabled inbox draining *item*'s owner's queue takes it once open (#4111).

    The ask's choice between the inbox and a run: an owner's inbox whose
    correlation prefix or priority floor leaves the item out would leave it
    open and unclaimed in no queue.
    """
    owner = getattr(item, "owner_agent_id", None)
    return owner is not None and await _an_inbox_takes(db, item, owner)


async def has_answer_consumer(
    db: Any, item: Any, *, previous_status: str | None = "blocked", status: str | None = None
) -> bool:
    """Whether an enabled automation of *item*'s owner agent takes its answered reopen.

    *status* reads the event as if the item already had it: at filing the item
    is still blocked, and the answer will reopen it (#4390).

    An enabled inbox whose pickup rule takes the item (:func:`_an_inbox_takes`,
    the dispatch's own clauses), or an enabled ``platform_event`` assignment of
    the owner subscribed to ``work_item.status_changed`` whose filter holds on
    the answered event. An item no agent owns is a person's: always answered
    as consumed. A listener of a disabled or deactivated owner is no consumer.
    """
    from app.models.agent import Agent
    from app.models.assignment import Assignment
    from app.services.assignment_pause import owner_not_deactivated

    owner = getattr(item, "owner_agent_id", None)
    if owner is None:
        return True
    if await _an_inbox_takes(db, item, owner):
        return True
    agent = await db.get(Agent, owner)
    if agent is None or not getattr(agent, "enabled", False):
        return False
    rows = (
        (
            await db.execute(
                select(Assignment).where(
                    Assignment.agent_id == owner,
                    Assignment.enabled.is_(True),
                    Assignment.trigger_type == "platform_event",
                    owner_not_deactivated(),
                )
            )
        )
        .scalars()
        .all()
    )
    payload = answered_event_payload(item, previous_status=previous_status)
    if status is not None:
        payload["status"] = status
    for assignment in rows:
        config = assignment.trigger_config if isinstance(assignment.trigger_config, dict) else {}
        if _listener_takes(config, payload):
            return True
    return False


def missing_consumer_warning(correlation_key: str | None) -> str:
    """The tool-result warning for a person's decision whose answer nothing will apply (#4390)."""
    keyed = f" keyed {correlation_key}" if correlation_key else ""
    return (
        f"no enabled automation of the owner agent takes the answer of this item{keyed}: when the "
        "person answers, it reopens and stays open, the answer flagged as not applied. Give the owner "
        "a listener of the answered work_item.status_changed (a Gate answered assignment) or a "
        "work-item inbox whose correlation prefix covers this key, or file it with an owner that has one."
    )


async def answer_consumer_warning(work_item_id: Any) -> str | None:
    """The warning to return when an agent files a ``needs_human`` item nothing will apply (#4390).

    Read at filing with the check the answer runs (:func:`has_answer_consumer`),
    on the reopen the answer makes. A warning, never a refusal: an owner may
    enable its listener later, and the #3127 replay then applies the answer.
    ``None`` when a consumer exists, the item is not a person's decision of an
    agent, or the read fails. Never raises.
    """
    from app.core.database import async_session
    from app.models.work_item import WorkItem

    try:
        wid = uuid.UUID(str(work_item_id))
    except (TypeError, ValueError):
        return None
    try:
        async with async_session() as db:
            item = await db.get(WorkItem, wid)
            if item is None or not item.needs_human or item.owner_agent_id is None:
                return None
            if await has_answer_consumer(db, item, previous_status="blocked", status="open"):
                return None
            key = item.correlation_key
    except Exception as exc:
        logger.warning("Answer consumer of work item %s not read: %s", work_item_id, format_exception_message(exc))
        return None
    return missing_consumer_warning(key)


def _answer_of(payload: Any) -> Mapping[str, Any] | None:
    answer = (payload or {}).get("answer") if isinstance(payload, Mapping) else None
    if not isinstance(answer, Mapping) or answer.get(REPLAYED_AT_KEY):
        return None
    return answer


def unapplied_answer(payload: Any) -> dict[str, Any] | None:
    """The answer of *payload* nothing was there to apply, not replayed since; else ``None``.

    Only the ``unapplied`` flag written at answer time decides (#5416): an
    answer without it is never read as unapplied.
    """
    answer = _answer_of(payload)
    return dict(answer) if answer is not None and answer.get(UNAPPLIED_KEY) is True else None


def waiting_answer(payload: Any) -> dict[str, Any] | None:
    """The answer of *payload* a consumer was there to take at answer time (``unapplied`` false, #5416)."""
    answer = _answer_of(payload)
    return dict(answer) if answer is not None and answer.get(UNAPPLIED_KEY) is False else None


async def items_with_runs_in_flight(db: Any, item_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """The ids among *item_ids* a queued, pending, delayed or running run was started for (#5416).

    A Gate answered listener run and an inbox run both carry the item's id as
    ``trigger_payload.work_item_id``: the answer is being taken, only later.
    """
    from app.models.assignment import AssignmentRun
    from app.services.assignment_engine import (ACTIVE_RUN_STATUSES,
                                                QUEUED_RUN_STATUS)

    if not item_ids:
        return set()
    by_text = {str(wid): wid for wid in item_ids}
    rows = (
        await db.execute(
            select(AssignmentRun.trigger_payload["work_item_id"].as_string()).where(
                AssignmentRun.status.in_([*ACTIVE_RUN_STATUSES, QUEUED_RUN_STATUS]),
                AssignmentRun.trigger_payload["work_item_id"].as_string().in_(list(by_text)),
            )
        )
    ).all()
    return {by_text[raw] for (raw,) in rows if raw in by_text}


async def replay_unapplied_answers(agent_id: uuid.UUID) -> list[uuid.UUID]:
    """Re-publish the answered reopen of *agent_id*'s open, unclaimed, unapplied answers.

    Once per item: each one is locked, its answer re-read, stamped
    ``replayed_at`` (the ``unapplied`` flag cleared) and committed before its
    event leaves, so a second resume finds nothing. An item whose consumer is
    still missing is left flagged. Returns the ids replayed. Never raises.
    """
    from app.core.database import async_session
    from app.models.work_item import WorkItem
    from app.services.work_item import publish_transition

    replayed: list[uuid.UUID] = []
    try:
        async with async_session() as db:
            rows = (
                await db.execute(
                    select(WorkItem.id, WorkItem.payload)
                    .where(
                        WorkItem.owner_agent_id == agent_id,
                        WorkItem.status == "open",
                        WorkItem.claimed_by_agent_id.is_(None),
                        WorkItem.action_mode.is_(None),
                    )
                    .order_by(WorkItem.created_at.desc())
                    .limit(REPLAY_SCAN)
                )
            ).all()
            candidates = [wid for wid, payload in rows if unapplied_answer(payload)]
            now = datetime.now(UTC)
            for wid in candidates:
                item = (
                    await db.execute(select(WorkItem).where(WorkItem.id == wid).with_for_update())
                ).scalar_one_or_none()
                if item is None or item.status != "open" or item.claimed_by_agent_id is not None:
                    await db.rollback()
                    continue
                answer = unapplied_answer(item.payload)
                if answer is None or not await has_answer_consumer(db, item):
                    await db.rollback()
                    continue
                answer.pop(UNAPPLIED_KEY, None)
                answer[REPLAYED_AT_KEY] = now.isoformat()
                item.payload = {**dict(item.payload or {}), "answer": answer}
                await db.commit()
                replayed.append(wid)
    except Exception as exc:
        logger.warning("Unapplied answers of agent %s not replayed: %s", agent_id, format_exception_message(exc))
    for wid in replayed:
        await publish_transition(wid, previous_status="blocked", answered=True)
    if replayed:
        logger.info("Replayed %d unapplied answer(s) of agent %s", len(replayed), agent_id)
    return replayed


_replay_tasks: set[asyncio.Task] = set()


def schedule_replay_after_commit(db: Any, assignment: Any) -> None:
    """Replay the unapplied answers of *assignment*'s agent once the caller's commit lands.

    Called by ``resume_assignment`` for a consumer trigger type; one replay
    per agent per session, whatever the number of its assignments resumed in
    one transaction (Enable fleet). A SAVEPOINT release is not the commit.
    """
    from sqlalchemy import event

    if getattr(assignment, "trigger_type", None) not in CONSUMER_TRIGGER_TYPES:
        return
    agent_id = getattr(assignment, "agent_id", None)
    session = getattr(db, "sync_session", None)
    if agent_id is None or session is None:
        return
    pending: set[uuid.UUID] | None = session.info.get(_SESSION_KEY)
    if pending is None:
        pending = set()
        session.info[_SESSION_KEY] = pending

        def _after_commit(sess: Any) -> None:
            try:
                if sess.in_nested_transaction():
                    return
                agents = list(sess.info.pop(_SESSION_KEY, None) or ())
                event.remove(sess, "after_commit", _after_commit)
                event.remove(sess, "after_rollback", _after_rollback)
                loop = asyncio.get_running_loop()
                for aid in agents:
                    task = loop.create_task(replay_unapplied_answers(aid))
                    _replay_tasks.add(task)
                    task.add_done_callback(_replay_tasks.discard)
            except Exception:  # pragma: no cover - never fail a commit
                logger.debug("Unapplied answer replay not scheduled", exc_info=True)

        def _after_rollback(sess: Any) -> None:
            try:
                if sess.in_nested_transaction():
                    return
                sess.info.pop(_SESSION_KEY, None)
                event.remove(sess, "after_commit", _after_commit)
                event.remove(sess, "after_rollback", _after_rollback)
            except Exception:  # pragma: no cover
                logger.debug("Unapplied answer replay not cleared", exc_info=True)

        event.listen(session, "after_commit", _after_commit)
        event.listen(session, "after_rollback", _after_rollback)
    pending.add(agent_id)
