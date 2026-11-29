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
  ``answered_decision_unapplied`` uses.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.core.utils import format_exception_message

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
#: A legacy answer (recorded before the flag existed) counts as never taken when the
#: item has not moved since it: its last activity is the answer itself.
_LEGACY_SLACK = timedelta(seconds=5)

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


def _inbox_takes(inbox: Any, item: Any) -> bool:
    prefix = getattr(inbox, "correlation_prefix", None)
    if not prefix:
        return True
    return str(getattr(item, "correlation_key", None) or "").startswith(prefix)


async def has_answer_consumer(db: Any, item: Any, *, previous_status: str | None = "blocked") -> bool:
    """Whether an enabled automation of *item*'s owner agent takes its answered reopen.

    An enabled ``platform_event`` assignment of the owner subscribed to
    ``work_item.status_changed`` whose filter holds on the answered event, or
    an enabled ``work_item`` inbox of the owner whose correlation prefix takes
    the key. An item no agent owns is a person's: always answered as consumed.
    The owner agent disabled, or deactivated, is no consumer.
    """
    from app.models.agent import Agent
    from app.models.assignment import Assignment
    from app.services.assignment_pause import owner_not_deactivated
    from app.services.work_item import assignment_inbox

    owner = getattr(item, "owner_agent_id", None)
    if owner is None:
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
                    Assignment.trigger_type.in_(CONSUMER_TRIGGER_TYPES),
                    owner_not_deactivated(),
                )
            )
        )
        .scalars()
        .all()
    )
    payload: dict[str, Any] | None = None
    for assignment in rows:
        if assignment.trigger_type == "work_item":
            inbox = assignment_inbox(assignment, agent)
            if inbox is not None and _inbox_takes(inbox, item):
                return True
            continue
        config = assignment.trigger_config if isinstance(assignment.trigger_config, dict) else {}
        if payload is None:
            payload = answered_event_payload(item, previous_status=previous_status)
        if _listener_takes(config, payload):
            return True
    return False


def unapplied_answer(payload: Any, *, last_activity_at: datetime | None = None) -> dict[str, Any] | None:
    """The answer of *payload* that nothing applied yet; ``None`` when there is none.

    Flagged ``unapplied`` at answer time and not replayed since; or a legacy
    answer (no flag either way) on an item that has not moved since it.
    """
    answer = (payload or {}).get("answer") if isinstance(payload, Mapping) else None
    if not isinstance(answer, Mapping) or answer.get(REPLAYED_AT_KEY):
        return None
    if answer.get(UNAPPLIED_KEY) is True:
        return dict(answer)
    if UNAPPLIED_KEY in answer or last_activity_at is None:
        return None
    answered_at = _parse(answer.get("answered_at"))
    if answered_at is None:
        return None
    moved = _aware(last_activity_at) - answered_at
    return dict(answer) if moved <= _LEGACY_SLACK else None


def _parse(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return _aware(datetime.fromisoformat(raw))
    except ValueError:
        return None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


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
                    select(WorkItem.id, WorkItem.payload, WorkItem.last_activity_at)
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
            candidates = [wid for wid, payload, last in rows if unapplied_answer(payload, last_activity_at=last)]
            now = datetime.now(UTC)
            for wid in candidates:
                item = (
                    await db.execute(select(WorkItem).where(WorkItem.id == wid).with_for_update())
                ).scalar_one_or_none()
                if item is None or item.status != "open" or item.claimed_by_agent_id is not None:
                    await db.rollback()
                    continue
                answer = unapplied_answer(item.payload, last_activity_at=item.last_activity_at)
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
