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

"""Whether the work in progress answers an A2A partner's task.

An A2A task runs as its exposure's run-as identity (``exposure.resolve_run_as``):
for a built-in agent, the account it was seeded with, usually an administrator,
or the user an administrator chose (``run_as``).
The caller is still an external partner, like a channel sender with no
account, so the platform-builder surface of its turn must not act with that
identity's reach for it: no trace inspection (an agent's traces hold its users'
conversations), and only the read half of the agent builder, acting as an
anonymous caller. ``agent_chat._turn_trace_tool_ids`` and
``agent_chat._platform_builder_actor`` read this scope.

The A2A executor opens the scope around its run, so every in-process hop of
the task (a consult, a transfer) inherits it with the asyncio context. A
background delegation crosses to the worker, so its execution payload carries
``PARTNER_TASK_PAYLOAD_KEY`` and the sub-agent adapter reopens the scope. An
assignment run the task starts records the same keys on its ``trigger_payload``
(``partner_scoped_payload``) and the assignment adapter reopens the scope.

An assignment run is built by ``assignment_engine`` with its own agent's
configured tools, as the run's acting user: the builder, flow, insights, fleet
and ROI tools that agent carries are wired as in any other run. The scope still
withholds the trace tools and ``computer_use`` there, and still limits
``list_runs``, ``get_run`` and ``list_work_items`` to the partner.

The scope also carries the partner principal that sent the task (its exposure
and OAuth client), so the one read the anonymous builder lends a partner task,
the run history of that same partner's own tasks (``a2a.partner_runs``), is
scoped by the partner and never by the run-as identity's reach. A delegation
carries it under ``PARTNER_PRINCIPAL_PAYLOAD_KEY``.

Nor does a partner task drive the run-as identity's enrolled machines: the
``computer_use`` suite is withheld (``withhold_runner_tools``), whatever the
agent carries. No exposure opts in.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import event, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.core.utils import safe_uuid

if TYPE_CHECKING:
    from app.tools.base import CompositeToolExecutor

#: Sub-agent execution payload key: the delegating run answered a partner's task.
PARTNER_TASK_PAYLOAD_KEY = "a2a_partner_task"
#: Sub-agent execution payload key: the partner principal that sent that task.
PARTNER_PRINCIPAL_PAYLOAD_KEY = "a2a_partner_principal"
#: Why a partner task has no ``computer_use`` function, as the model is told.
RUNNERS_WITHHELD_REASON = "an external A2A partner's task never drives an enrolled machine"
#: Why a partner task lacks a platform tool its agent carries, as the model is told (#6513).
PLATFORM_TOOLS_WITHHELD_REASON = (
    "this turn answers an external A2A partner, which gets only a read-only part of the platform tools"
)


@dataclass(frozen=True)
class PartnerPrincipal:
    """The partner a task answers: the exposure it reached and the OAuth client it
    authenticated as. Task reads are already scoped to this pair. *task_id* names
    the partner task, for the audit row of each read the opt-in lends (#2638).
    *run_as_user_id* is the identity the task acts as: the opt-in lends the reads
    of that identity alone, never of one chosen while the task runs (#7507)."""

    exposure_id: uuid.UUID
    client_id: str
    task_id: uuid.UUID | None = None
    run_as_user_id: uuid.UUID | None = None

    def as_payload(self) -> dict[str, str]:
        payload = {"exposure_id": str(self.exposure_id), "client_id": self.client_id}
        if self.task_id is not None:
            payload["task_id"] = str(self.task_id)
        if self.run_as_user_id is not None:
            payload["run_as_user_id"] = str(self.run_as_user_id)
        return payload


_PARTNER_TASK: ContextVar[bool] = ContextVar("a2a_partner_task", default=False)
_PARTNER_PRINCIPAL: ContextVar[PartnerPrincipal | None] = ContextVar("a2a_partner_principal", default=None)


def _register_listener_resets() -> None:
    """Keep the scope off the event bus (#2841).

    An event a partner task raises (a work item it cancels, a signal it records)
    is heard by listeners that start internal work: platform-event assignment
    runs, flows, task watches. That work reacts to the event; it is not a hop of
    the task, so it runs outside the scope, its audit and builder surface its own.
    The task's own hops (a consult, a transfer, a delegation, an assignment it
    starts with ``delegate_to_assignment``) never go through the bus and keep it."""
    from app.services.event_bus import reset_for_listeners

    reset_for_listeners(_PARTNER_TASK, False)
    reset_for_listeners(_PARTNER_PRINCIPAL, None)


_register_listener_resets()


@contextlib.contextmanager
def partner_task_scope(active: bool = True, *, principal: PartnerPrincipal | None = None) -> Iterator[None]:
    """Scope in which the work answers an A2A partner's task; a no-op when *active* is false.

    *principal* names the partner; without one the scope still narrows the
    builder, and lends no run history."""
    if not active:
        yield
        return
    token = _PARTNER_TASK.set(True)
    principal_token = _PARTNER_PRINCIPAL.set(principal)
    try:
        yield
    finally:
        _PARTNER_PRINCIPAL.reset(principal_token)
        _PARTNER_TASK.reset(token)


def in_partner_task() -> bool:
    """Whether the current work answers an A2A partner's task."""
    return _PARTNER_TASK.get()


def current_partner() -> PartnerPrincipal | None:
    """The partner the current work answers, ``None`` outside a partner task or when it is not known."""
    return _PARTNER_PRINCIPAL.get() if _PARTNER_TASK.get() else None


def partner_principal_payload() -> dict[str, str] | None:
    """The current partner as a delegation payload value, ``None`` when there is none."""
    partner = current_partner()
    return partner.as_payload() if partner is not None else None


def partner_scoped_payload(payload: dict | None) -> dict | None:
    """*payload* as an assignment run records it: the current partner-task scope, and only that.

    An assignment run started while answering a partner's task (``delegate_to_assignment``,
    then whatever that run chains) records the scope on its ``trigger_payload``, and the
    assignment worker reopens it (``queued_partner_task``, ``queued_partner_principal``).
    The scope keys a caller's payload carries (a webhook body, a flow's data) are
    dropped first: a principal named there would lend that partner's run history."""
    payload = _without_scope(payload)
    if not in_partner_task():
        return payload
    return {
        **(payload or {}),
        PARTNER_TASK_PAYLOAD_KEY: True,
        PARTNER_PRINCIPAL_PAYLOAD_KEY: partner_principal_payload(),
    }


def _without_scope(payload: dict | None) -> dict | None:
    if payload is None:
        return None
    return {k: v for k, v in payload.items() if k not in (PARTNER_TASK_PAYLOAD_KEY, PARTNER_PRINCIPAL_PAYLOAD_KEY)}


def _same_partner(a: PartnerPrincipal | None, b: PartnerPrincipal | None) -> bool:
    return a is not None and b is not None and (a.exposure_id, a.client_id) == (b.exposure_id, b.client_id)


def carry_partner_scope(
    payload: dict | None, previous: dict | None = None, *, name_partner: bool = True
) -> dict | None:
    """*payload* as a work item stores it when it is created or its payload written.

    The scope keys a writer's payload names are dropped. A scope the stored
    payload (*previous*) carries is kept, whoever writes; when another partner's
    task writes it, it keeps the scope but names no partner, so the run it
    starts lends neither partner's run history. Otherwise an item written while
    answering a partner's task takes that task's scope. A run the item starts
    later reopens it (:func:`reopened_partner_scope`), as an assignment run
    does from its trigger payload. *name_partner* False scopes it without
    naming the partner: an item it edits is not its own."""
    if previous is None or not queued_partner_task(previous):
        scoped = partner_scoped_payload(payload)
        if scoped is not None and not name_partner and queued_partner_task(scoped):
            scoped = {**scoped, PARTNER_PRINCIPAL_PAYLOAD_KEY: None}
        return scoped
    principal = previous.get(PARTNER_PRINCIPAL_PAYLOAD_KEY)
    if in_partner_task() and not _same_partner(current_partner(), queued_partner_principal(previous)):
        principal = None
    return {**(_without_scope(payload) or {}), PARTNER_TASK_PAYLOAD_KEY: True, PARTNER_PRINCIPAL_PAYLOAD_KEY: principal}


#: What a run acts on: writing one of these on a work item scopes it.
_ITEM_CONTENT = ("title", "description", "payload", "attachment_file_ids", "owner_agent_id")


def _scope_written_items(session: Session, _context: Any, _instances: Any) -> None:
    """Scope every work item a partner's task writes, whichever service writes it.

    An item of the run-as identity that a partner's task edits takes the scope
    but names no partner: editing it never makes it the partner's, and revoking
    the exposure never cancels it."""
    if not in_partner_task():
        return
    from app.models.work_item import WorkItem

    for item in [*session.new, *session.dirty]:
        if not isinstance(item, WorkItem):
            continue
        created = item in session.new
        previous = None
        if not created:
            attrs = sa_inspect(item).attrs
            if not any(attrs[name].history.has_changes() for name in _ITEM_CONTENT):
                continue
            history = attrs["payload"].history
            previous = history.deleted[0] if history.deleted else item.payload
        scoped = carry_partner_scope(item.payload, previous, name_partner=created)
        if scoped != item.payload:
            item.payload = scoped


event.listen(Session, "before_flush", _scope_written_items)


async def exposure_revoked(db: Any, payload: Any) -> bool:
    """Whether the exposure of the partner *payload* names is revoked or gone."""
    partner = queued_partner_principal(payload)
    if partner is None:
        return False
    from app.models.a2a import A2AExposure

    live = await db.execute(
        select(A2AExposure.id).where(A2AExposure.id == partner.exposure_id, A2AExposure.revoked_at.is_(None))
    )
    return live.scalar_one_or_none() is None


def reopened_partner_scope(payload: Any) -> contextlib.AbstractContextManager[None]:
    """The partner-task scope a queued payload records, reopened around the run it starts."""
    return partner_task_scope(queued_partner_task(payload), principal=queued_partner_principal(payload))


def public_partner_scope(payload: dict | None) -> dict | None:
    """*payload* as a read shows it: whether it carries a partner-task scope, never the partner."""
    if payload is None or PARTNER_PRINCIPAL_PAYLOAD_KEY not in payload:
        return payload
    return {k: v for k, v in payload.items() if k != PARTNER_PRINCIPAL_PAYLOAD_KEY}


def queued_partner_principal(payload: Any) -> PartnerPrincipal | None:
    """The partner a queued sub-agent task answers, read back from its payload.

    Anything malformed answers ``None``: no partner, so no run history lent."""
    if not queued_partner_task(payload):
        return None
    value = payload.get(PARTNER_PRINCIPAL_PAYLOAD_KEY)
    if not isinstance(value, Mapping):
        return None
    client_id = value.get("client_id")
    try:
        exposure_id = uuid.UUID(str(value.get("exposure_id")))
    except ValueError:
        return None
    if not isinstance(client_id, str) or not client_id:
        return None
    try:
        task_id = uuid.UUID(str(value["task_id"])) if value.get("task_id") else None
    except ValueError:
        task_id = None
    return PartnerPrincipal(
        exposure_id=exposure_id,
        client_id=client_id,
        task_id=task_id,
        run_as_user_id=safe_uuid(value.get("run_as_user_id")),
    )


def queued_partner_task(payload: Any) -> bool:
    """Whether a queued sub-agent task was delegated by a run answering a partner's task."""
    return isinstance(payload, Mapping) and payload.get(PARTNER_TASK_PAYLOAD_KEY) is True


def withhold_runner_tools(composite: CompositeToolExecutor) -> bool:
    """Withhold the ``computer_use`` suite from a partner's task, and say whether it did.

    The suite drives the run-as identity's enrolled machines (shell, files,
    screenshots, input), a reach an external caller is never lent. Outside a
    partner task nothing is recorded and the answer is ``False``: the builder
    wires the suite as usual."""
    if not in_partner_task():
        return False
    from app.services.builtin_tools import build_computer_use_tools

    defs, _ = build_computer_use_tools(
        user_id=None, is_admin=False, user_group_ids=[], agent_runner_ids=[], agent_runner_labels=[]
    )
    composite.withhold([d.name for d in defs], RUNNERS_WITHHELD_REASON)
    return True
