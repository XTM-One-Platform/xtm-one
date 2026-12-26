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

"""What a consulted turn sent to external partners, kept for the day it is cut (#6768).

A consulted turn has neither a run nor a conversation of its own on its A2A
delegations, so once a rollout or the caller's budget stopped it, nothing said a
partner task had been started and no later run was allowed to collect it.

* :class:`ConsultPartnerTasks` is the list one consult keeps. The consult handler
  makes it, the consulted turn's delegation tools write into it
  (``CallingRun.partner_tasks``), and a consult made inside the consulted turn
  writes into its own list and its parents'.
* When the consult is cut, :func:`secure_partner_tasks` makes sure each task has its
  delegation row (a task cut while it was being waited for may have none), the
  durable ask names each task (:func:`ask_note`), and :func:`tie_to_work_item`
  records the ask on the rows: the run dispatched for that ask may then collect
  them (``delegation._scoped_to_caller``).

A consult that ends by itself never reads the list: nothing changes for it.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The key of the list in the integration build context of a consulted turn.
CONSULT_PARTNER_TASKS_KEY = "consult_partner_tasks"

#: Nothing left for the partner yet (pre-flight, token).
_IDLE = "idle"
#: The request left and the partner has not named a task.
_SENDING = "sending"
_RUNNING = "running"
_COMPLETED = "completed"
#: The partner answered in the send itself: no task exists to collect.
_ANSWERED = "answered"
#: The partner asked a question; the turn's teardown cancels that task (FR-025).
_ASKED = "asked"
_ENDED = "ended"
#: The attempt says nothing about the task (a refused collect).
_DROPPED = "dropped"

_LISTED = frozenset({_SENDING, _RUNNING, _COMPLETED, _ANSWERED})

#: The longest partner-chosen task id written in a work item.
_TASK_ID_MAX_CHARS = 512


@dataclass(eq=False)
class PartnerSend:
    """One call of a delegation tool, as far as it got."""

    agent_id: uuid.UUID
    user_id: uuid.UUID
    agent_name: str
    integration_id: uuid.UUID
    target_id: uuid.UUID | None
    partner: str
    protocol_version: str
    signature_state: str
    #: The call carried a message; without one it only collects.
    submits: bool
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    delegation_id: uuid.UUID | None = None
    task_id: str | None = None
    state: str = _IDLE
    in_attempt: bool = True
    #: The durable ask the task was handed to, once there is one.
    work_item_id: str | None = None

    def submitting(self, delegation_id: uuid.UUID, task_id: str | None) -> None:
        """The request is about to leave. *task_id* only once its ownership was checked."""
        self.delegation_id = delegation_id
        self.task_id = task_id
        self.state = _RUNNING if task_id else _SENDING

    def named(self, task_id: str | None) -> None:
        """The partner named the task."""
        if task_id:
            self.task_id = task_id
            self.state = _RUNNING

    def settle(self, result: Any) -> None:
        """Record what the call came back with, its own record committed."""
        from app.models.a2a import (
            OUTCOME_COMPLETED,
            OUTCOME_CREDENTIAL_REJECTED,
            OUTCOME_REFUSED_PREFLIGHT,
            OUTCOME_TIMEOUT,
            OUTCOME_UNREACHABLE,
        )

        self.in_attempt = False
        self.task_id = self.task_id or result.partner_task_id
        if result.still_running:
            self.state = _RUNNING
        elif result.outcome == OUTCOME_COMPLETED:
            if result.needs_input:
                self.state = _ASKED
            else:
                self.state = _COMPLETED if self.task_id else _ANSWERED
        elif result.outcome == OUTCOME_REFUSED_PREFLIGHT:
            self.state = _DROPPED
        elif result.outcome in (OUTCOME_UNREACHABLE, OUTCOME_CREDENTIAL_REJECTED):
            # About the call, not the task: one the partner named may still run.
            self.state = _RUNNING if self.state == _RUNNING else _DROPPED
        elif result.outcome == OUTCOME_TIMEOUT and not self.task_id:
            self.state = _SENDING
        else:
            self.state = _ENDED


class ConsultPartnerTasks:
    """The partner work of one consulted turn, and of the consults it made."""

    def __init__(self, parent: ConsultPartnerTasks | None = None) -> None:
        self._parent = parent
        self._sends: list[PartnerSend] = []
        self._cut = False

    def begin(self, *, calling: Any, integration: Any, target: Any, partner: str, submits: bool) -> PartnerSend:
        """Open the record of one delegation call, here and in the consults above."""
        send = PartnerSend(
            agent_id=calling.agent_id,
            user_id=calling.user_id,
            agent_name=calling.agent_name or "",
            integration_id=integration.id,
            target_id=getattr(target, "id", None),
            partner=partner,
            protocol_version=getattr(target, "agreed_protocol_version", None) or "",
            signature_state=getattr(target, "signature_state", None) or "",
            submits=submits,
        )
        holder: ConsultPartnerTasks | None = self
        while holder is not None:
            holder._sends.append(send)
            holder = holder._parent
        return send

    def mark_cut(self) -> None:
        """The consult is being stopped, and its question asked again elsewhere."""
        self._cut = True

    @property
    def cut(self) -> bool:
        return self._cut or (self._parent is not None and self._parent.cut)

    def pending(self) -> list[PartnerSend]:
        """The work whose answer goes with this turn, one entry per partner task."""
        latest: dict[Any, PartnerSend] = {}
        for send in self._sends:
            if send.state in (_IDLE, _DROPPED):
                continue
            key = (send.integration_id, send.task_id) if send.task_id else id(send)
            latest[key] = send
        return [send for send in latest.values() if send.state in _LISTED]

    def hands_over(self, task_id: str) -> bool:
        """Whether *task_id* still runs and outlives this turn, because the consult is cut."""
        return self.cut and any(s.task_id == task_id and s.state == _RUNNING for s in self.pending())


async def secure_partner_tasks(sends: list[PartnerSend]) -> None:
    """Give every named task its delegation row. Never raises.

    A task cut while the call was waiting for it has none when the partner takes no callback.
    """
    for send in sends:
        if not send.task_id:
            continue
        try:
            await _ensure_row(send)
        except Exception as exc:
            logger.warning(
                "Partner task %s of a cut consult not recorded: %s", send.task_id, format_exception_message(exc)
            )


async def free_held_rows(sends: list[PartnerSend]) -> None:
    """Give back the callback claims the stopped turn's own calls held. Never raises.

    Last, once the rows name the ask: an answer collected from here on is announced for it.
    """
    from app.a2a.client.delegation import _release_pending_claim, _spawn_collect

    for send in sends:
        if not send.in_attempt or not send.task_id or send.delegation_id is None:
            continue
        send.in_attempt = False
        if await _release_pending_claim(send.delegation_id):
            _spawn_collect(send.delegation_id)


def _rows_of(send: PartnerSend) -> list[Any]:
    """The conditions of *send*'s own rows: a consulted turn's, so with no run and no conversation."""
    from app.models.a2a import A2ADelegation

    return [
        A2ADelegation.integration_id == send.integration_id,
        A2ADelegation.partner_task_id == send.task_id,
        A2ADelegation.agent_id == send.agent_id,
        A2ADelegation.user_id == send.user_id,
        A2ADelegation.run_ref.is_(None),
        A2ADelegation.conversation_ref.is_(None),
    ]


async def _ensure_row(send: PartnerSend) -> None:
    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert

    from app.core.database import async_session
    from app.models.a2a import MECHANISM_ASKED, A2ADelegation

    found = select(A2ADelegation.id).where(*_rows_of(send)).limit(1)
    if send.in_attempt and send.submits:
        # A message sent into a task that had already answered starts it again:
        # its concluded row is not the record of what runs now.
        found = found.where(A2ADelegation.outcome.is_(None))
    async with async_session() as db:
        if (await db.execute(found)).scalar_one_or_none() is not None:
            return
        await db.execute(
            insert(A2ADelegation)
            .values(
                id=send.delegation_id or uuid.uuid4(),
                integration_id=send.integration_id,
                target_id=send.target_id,
                agent_id=send.agent_id,
                user_id=send.user_id,
                partner_task_id=send.task_id,
                protocol_version=send.protocol_version,
                signature_state=send.signature_state,
                mechanism=MECHANISM_ASKED,
                submitted_at=send.started_at,
            )
            .on_conflict_do_nothing(index_elements=[A2ADelegation.id])
        )
        await db.commit()


async def tie_to_work_item(sends: list[PartnerSend], *, work_item_id: str, agent_id: str) -> None:
    """Record the durable ask on the rows of the consulted agent's own tasks. Never raises.

    A task an earlier ask was given, that this consult was collecting, goes to this ask.

    Another agent's task (a consult made inside the consulted turn) is left alone: the
    run of this ask is not that agent's.
    """
    from sqlalchemy import update

    from app.core.database import async_session
    from app.models.a2a import A2ADelegation

    own = [s for s in sends if s.task_id and str(s.agent_id) == str(agent_id)]
    if not own:
        return
    try:
        async with async_session() as db:
            for send in own:
                await db.execute(
                    update(A2ADelegation)
                    .where(*_rows_of(send))
                    .values(work_item_ref=uuid.UUID(str(work_item_id)))
                    .execution_options(synchronize_session=False)
                )
            await db.commit()
    except Exception as exc:
        logger.warning(
            "Partner tasks of a cut consult not tied to work item %s: %s", work_item_id, format_exception_message(exc)
        )
        return
    for send in own:
        send.work_item_id = str(work_item_id)


def ask_note(sends: list[PartnerSend], *, agent_id: str) -> str:
    """The section of the durable ask that names the partner work already started, or ``""``."""
    if not sends:
        return ""
    lines = "\n".join(_line(send, reader_id=agent_id) for send in sends)
    return (
        "\n\n## Partner work already started\n\n"
        "Before it was stopped, your consulted turn had sent work to external partners. Do not send it "
        "again: a second send starts a second copy at the partner. To collect a task, call the same "
        "partner's delegation tool with continue_task_id set to its id and NO message. While one is still "
        "running, this item can wait for it: status blocked, with blocked_on_refs kind a2a_task and the id.\n"
        f"{lines}"
    )


def caller_note(sends: list[PartnerSend], *, target_id: str, target_name: str) -> str:
    """What a caller is told when no durable ask carries the partner work, or ``""``."""
    if not sends:
        return ""
    lines = "\n".join(_line(send, reader_id=target_id) for send in sends)
    return (
        f"\n\nBefore it was stopped, {target_name} had sent work to external partners. If you ask again, copy "
        "this list into the question: each task is collected with continue_task_id set to its id and NO "
        f"message, never sent again.\n{lines}"
    )


def _line(send: PartnerSend, *, reader_id: str) -> str:
    from app.a2a.client.tool import _card_text

    partner = _card_text(send.partner) or "an unnamed partner"
    if send.state == _ANSWERED:
        said = "it answered at once, with no task to collect: the work was done, only the answer was lost"
    elif send.task_id is None:
        said = (
            "the work was being sent and no task id came back: it may have reached the partner. Find out what "
            "the partner received before you send it again"
        )
    else:
        # The partner chose the id: quoted as data, whole or not at all.
        whole = len(send.task_id) <= _TASK_ID_MAX_CHARS
        named = f"task {json.dumps(send.task_id)}" if whole else "a task whose id is too long to be written here"
        if send.state == _COMPLETED:
            said = f"{named}, finished: only the answer was lost, collect it"
        else:
            said = f"{named}, still running when the consult stopped"
    if str(send.agent_id) == str(reader_id):
        return f"- {partner}: {said}."
    starter = f"{send.agent_name or 'another agent'} (agent {send.agent_id})"
    if send.work_item_id:
        return f"- {partner}, started by {starter}: {said}. Work item {send.work_item_id} of that agent collects it."
    return f"- {partner}, started by {starter}: {said}. Only that agent can collect it: name it when you consult it."
