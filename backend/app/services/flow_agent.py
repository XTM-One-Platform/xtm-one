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

"""Flow agents: an agent whose every turn runs a flow (#4749).

An agent whose ``llm_model_source`` is ``"flow"`` never chats and holds no
tools: each turn starts a run of the flow ``config["flow"]`` names, with the
message as its input, and answers the run's final output. A connected platform
calls agents only (an OpenCTI playbook step lists the agents bound to an intent
and calls one by slug), so a flow agent bound to an intent is how such a step
hands its bundle to a flow: a flow that walks the bundle, has a decision model
classify each entry and gives an agent only the entries that need one costs
one call per batch, not one per entry.

``config["flow"]``::

    {"flow_id": "<flow uuid>",
     "wait": true,               # optional, default true
     "timeout_seconds": 900}     # optional, 10 .. the flow run deadline

The input is the message: a JSON document it carries (a STIX bundle after a
``--- STIX BUNDLE ---`` line, as a playbook sends it) is passed whole as
``payload.document`` and the text before it as ``payload.instructions``; any
other message is ``payload.message``. The flow's manual trigger reads them
(``{{trigger.payload.document.objects}}``); a chat trigger gets a plain
message only.

The run is the turn's user's, like a run started by hand: the flow must be
active and visible to that user. With ``wait`` the turn waits for the run and
answers its final output, uncut (``final_step_output``: the last completed
step's primary output, so a ``util.stop`` result or the last agent's answer),
which is what a transformer step parses; a run still active after
``timeout_seconds`` is stopped and the turn fails. Without ``wait`` the turn
answers at once with the run's id, for a consumer step that expects nothing
back.

The turn is metered like any agent turn; the flow's agent nodes are metered as
in any flow run. An assignment refuses a flow agent: its run has no chat model
to drive.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The key of ``Agent.config`` a flow agent reads.
FLOW_CONFIG_KEY = "flow"

#: How long a turn waits for its run by default, and the floor of the setting.
DEFAULT_TIMEOUT_SECONDS = 900
MIN_TIMEOUT_SECONDS = 10

#: How often a waiting turn reads its run's status.
POLL_SECONDS = 2.0

#: ``trigger_context["source"]`` of a run a flow agent started.
FLOW_AGENT_TRIGGER_SOURCE = "flow_agent"

#: The envelope's ``error_code`` of a failed flow agent turn.
FLOW_AGENT_FAILED_CODE = "flow_agent_failed"

#: The error of an assignment run on a flow agent.
FLOW_AGENT_RUNS_NO_ASSIGNMENT = (
    "This agent runs a flow on each turn and has no chat model to drive an "
    "assignment. Call it from a chat, a platform playbook step or a flow, or "
    "schedule the flow itself."
)


class FlowAgentConfigError(ValueError):
    """A ``config.flow`` that cannot drive a flow agent."""


@dataclass(frozen=True)
class FlowAgentConfig:
    flow_id: uuid.UUID
    wait: bool = True
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS


def _max_timeout_seconds() -> int:
    from app.core.config import settings

    return max(int(getattr(settings, "flow_run_timeout_seconds", 86400) or 86400), MIN_TIMEOUT_SECONDS)


def parse_flow_agent_config(config: Any) -> FlowAgentConfig:
    """The ``config.flow`` of a flow agent; raises :class:`FlowAgentConfigError`."""
    section = (config or {}).get(FLOW_CONFIG_KEY) if isinstance(config, dict) else None
    if not isinstance(section, dict):
        raise FlowAgentConfigError("A flow agent needs config.flow, an object with the flow_id of the flow it runs.")
    try:
        flow_id = uuid.UUID(str(section.get("flow_id") or ""))
    except ValueError:
        raise FlowAgentConfigError("config.flow.flow_id must be the id of a flow.") from None
    wait = section.get("wait", True)
    if not isinstance(wait, bool):
        raise FlowAgentConfigError("config.flow.wait must be true or false.")
    timeout = section.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    ceiling = _max_timeout_seconds()
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not MIN_TIMEOUT_SECONDS <= timeout <= ceiling:
        raise FlowAgentConfigError(
            f"config.flow.timeout_seconds must be a whole number of seconds from {MIN_TIMEOUT_SECONDS} to {ceiling}."
        )
    return FlowAgentConfig(flow_id=flow_id, wait=wait, timeout_seconds=timeout)


def is_flow_agent(agent: Any) -> bool:
    from app.llm.agent_model import LLM_MODEL_SOURCE_FLOW

    return getattr(agent, "llm_model_source", None) == LLM_MODEL_SOURCE_FLOW


def flow_input(text: str) -> dict[str, Any]:
    """The run parameters a turn's message gives the flow's entry trigger.

    A JSON document the message carries is passed whole (``document``), the
    text ahead of it as ``instructions`` (also the manual trigger's
    ``prompt``); otherwise the message itself, as ``message`` (what a chat
    trigger reads) and ``prompt``.
    """
    from app.tools.session_input import locate_input_document

    text = text or ""
    found = locate_input_document(text)
    if found is None:
        return {"message": text, "prompt": text}
    document, start, _end = found
    instructions = text[:start].strip()
    # The delimiter line a platform puts ahead of the document is no instruction.
    lines = instructions.splitlines()
    if lines and lines[-1].strip().startswith("---") and lines[-1].strip().endswith("---"):
        instructions = "\n".join(lines[:-1]).strip()
    # The document is stored once: the run's payload keeps no second copy of it.
    return {"document": document, "instructions": instructions, "prompt": instructions}


@dataclass(frozen=True)
class FlowTurn:
    """A flow agent turn's answer: the run's output, or why there is none."""

    content: str
    error: bool = False
    # A run was created: work may have been done, so a failure is not refunded.
    run_started: bool = False
    run_id: uuid.UUID | None = None


def _failed(message: str, *, run_id: uuid.UUID | None = None) -> FlowTurn:
    return FlowTurn(content=message, error=True, run_started=run_id is not None, run_id=run_id)


async def run_flow_turn(db: AsyncSession, agent: Any, *, text: str, user_id: Any) -> FlowTurn:
    """Run the flow *agent* names on *text* for *user_id* and answer its output."""
    from sqlalchemy import select

    from app.api.v1.helpers import get_user_group_ids, user_visible_filter
    from app.core.database import release_db_connection_before_loop
    from app.models.flow import FLOW_STATUS_ACTIVE, Flow
    from app.models.flow_run import FLOW_RUN_ACTIVE_STATUSES, FLOW_RUN_STATUS_COMPLETED, FlowRun
    from app.models.user import User
    from app.services import orchestration_engine as engine
    from app.services.assignment_pause import FlowOwnerDeactivatedError
    from app.services.flow_runner import (
        TriggerParametersError,
        create_flow_run,
        final_step_output,
        manual_run_trigger,
        stop_flow_run,
    )

    try:
        config = parse_flow_agent_config(getattr(agent, "config", None))
    except FlowAgentConfigError as exc:
        return _failed(f"Error: {exc}")
    try:
        user_uuid = uuid.UUID(str(user_id))
    except ValueError:
        return _failed("Error: a flow agent runs its flow as a user; this turn has none.")
    user = await db.get(User, user_uuid)
    if user is None:
        return _failed("Error: a flow agent runs its flow as a user; this turn has none.")
    group_ids = await get_user_group_ids(db, user.id)
    flow = (
        await db.execute(
            select(Flow).where(
                Flow.id == config.flow_id,
                user_visible_filter(Flow, user.id, group_ids, is_admin=bool(user.is_admin)),
            )
        )
    ).scalar_one_or_none()
    if flow is None:
        return _failed("Error: the flow this agent runs is not found, or not shared with you.")
    if flow.status != FLOW_STATUS_ACTIVE:
        return _failed(f"Error: the flow '{flow.name}' is not active: activate it in the flow builder.")
    try:
        _entry, trigger_type, trigger_payload = manual_run_trigger(flow.graph or {}, flow_input(text))
    except LookupError:
        return _failed(f"Error: the flow '{flow.name}' has no trigger node.")
    except TriggerParametersError as exc:
        return _failed(f"Error: the input does not match the run parameters of '{flow.name}': {'; '.join(exc.errors)}")
    try:
        run = await create_flow_run(
            db,
            flow,
            trigger_type=trigger_type,
            trigger_payload=trigger_payload,
            trigger_context={"source": FLOW_AGENT_TRIGGER_SOURCE, "agent_id": str(getattr(agent, "id", ""))},
            user_id=user.id,
        )
    except FlowOwnerDeactivatedError:
        return _failed(f"Error: the owner of the flow '{flow.name}' is deactivated.")
    run_id = run.id
    await db.commit()
    await engine.notify_orchestration_wake()
    if not config.wait:
        return FlowTurn(content=f"Flow '{flow.name}' started: run {run_id}.", run_started=True, run_id=run_id)

    deadline = time.monotonic() + config.timeout_seconds
    while True:
        await release_db_connection_before_loop(db)
        await asyncio.sleep(POLL_SECONDS)
        status = await db.scalar(select(FlowRun.status).where(FlowRun.id == run_id))
        if status not in FLOW_RUN_ACTIVE_STATUSES:
            break
        if time.monotonic() >= deadline:
            row = await db.get(FlowRun, run_id, with_for_update=True)
            if row is not None:
                await stop_flow_run(
                    db,
                    row,
                    step_error="The agent that started this run stopped waiting for it.",
                    command_reason="The flow agent that started this run timed out.",
                )
            await db.commit()
            return _failed(
                f"Error: the flow '{flow.name}' did not finish within {config.timeout_seconds} seconds; "
                f"its run {run_id} was stopped.",
                run_id=run_id,
            )

    row = await db.get(FlowRun, run_id, populate_existing=True)
    if row is None or row.status != FLOW_RUN_STATUS_COMPLETED:
        reason = (row.error if row is not None else None) or (row.status if row is not None else "vanished")
        return _failed(f"Error: the run {run_id} of the flow '{flow.name}' ended {reason}.", run_id=run_id)
    output = await final_step_output(db, run_id)
    if not output.strip():
        return _failed(f"Error: the run {run_id} of the flow '{flow.name}' ended with no output.", run_id=run_id)
    return FlowTurn(content=output, run_started=True, run_id=run_id)
