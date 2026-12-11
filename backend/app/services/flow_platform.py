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

"""Flows a connected platform calls (#4749).

A flow whose graph holds a ``trigger.platform`` node (``PLATFORM_TRIGGER_KIND``)
is offered to the connected platforms - an OpenCTI playbook step - once it is
active: ``callable_flows`` lists the ones the calling user may run,
``start_platform_flow`` starts one with the JSON the platform sends
(``document``, such as a playbook's STIX bundle) and its text
(``instructions``), and ``wait_for_run`` waits for the run's end, stopping a
run still going past the caller's timeout. ``run_result`` is what the platform
reads back: the run's status and its final output, uncut.

The routes are ``api/v1/flow_platform.py`` (``/api/v1/platform/flows``). The
run is the calling user's, like a manual run: the flow must be visible to them
and its owner active (``create_flow_run``), and the route refuses a flow that
needs a model while AI is off. The run is metered like any other: by its agent nodes.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.flow import FLOW_STATUS_ACTIVE, Flow
from app.models.flow_run import FLOW_RUN_ACTIVE_STATUSES, FLOW_RUN_STATUS_COMPLETED, FlowRun
from app.models.user import User
from app.services.flow_catalog import PLATFORM_TRIGGER_KIND
from app.services.flow_runner import find_trigger_nodes

#: The run's ``trigger_type`` (``trigger.<type>`` is the node the walker starts from).
PLATFORM_TRIGGER_TYPE = PLATFORM_TRIGGER_KIND.removeprefix("trigger.")
#: How long a call waits for its run by default, and the floor of the setting;
#: the ceiling is the flow run deadline (``settings.flow_run_timeout_seconds``).
DEFAULT_TIMEOUT_SECONDS = 600
MIN_TIMEOUT_SECONDS = 10
#: How often a waiting call reads its run's status.
POLL_SECONDS = 2.0


class FlowPlatformError(Exception):
    """A call refused before a run exists: the HTTP status and its reason."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class CallableFlow:
    flow: Flow
    #: The ``trigger.platform`` node a call starts from.
    entry: dict[str, Any]

    @property
    def description(self) -> str:
        text = str((self.entry.get("config") or {}).get("description") or "").strip()
        return text or (self.flow.description or "")


def platform_entry(flow: Flow) -> dict[str, Any] | None:
    """The ``trigger.platform`` node of *flow*, if it has one."""
    nodes = find_trigger_nodes(flow.graph or {}, PLATFORM_TRIGGER_KIND)
    return nodes[0] if nodes else None


def max_timeout_seconds() -> int:
    from app.core.config import settings

    return max(MIN_TIMEOUT_SECONDS, int(settings.flow_run_timeout_seconds))


def clamp_timeout(seconds: int | None) -> int:
    if seconds is None:
        return min(DEFAULT_TIMEOUT_SECONDS, max_timeout_seconds())
    return max(MIN_TIMEOUT_SECONDS, min(int(seconds), max_timeout_seconds()))


async def _visible_active_flows(db: AsyncSession, user: User, *, is_admin: bool, flow_id: uuid.UUID | None = None):
    from app.api.v1.helpers import get_user_group_ids, user_visible_filter
    from app.services.assignment_pause import owner_not_deactivated

    group_ids = await get_user_group_ids(db, user.id)
    query = select(Flow).where(
        Flow.status == FLOW_STATUS_ACTIVE,
        owner_not_deactivated(Flow),
        user_visible_filter(Flow, user.id, group_ids, is_admin=is_admin),
    )
    if flow_id is not None:
        query = query.where(Flow.id == flow_id)
    return (await db.execute(query.order_by(Flow.name))).scalars().all()


async def callable_flows(db: AsyncSession, user: User) -> list[CallableFlow]:
    """The active flows with a platform trigger that *user* may run.

    A picker, so three-tier for an administrator too: their own, shared and
    company-managed flows, not every flow of the platform.
    """
    found: list[CallableFlow] = []
    for flow in await _visible_active_flows(db, user, is_admin=False):
        entry = platform_entry(flow)
        if entry is not None:
            found.append(CallableFlow(flow=flow, entry=entry))
    return found


async def get_callable_flow(db: AsyncSession, user: User, flow_id: str) -> CallableFlow:
    """The flow *flow_id* names, if *user* may call it from a platform."""
    try:
        fid = uuid.UUID(str(flow_id))
    except ValueError:
        raise FlowPlatformError(404, "Flow not found") from None
    rows = await _visible_active_flows(db, user, is_admin=bool(user.is_admin), flow_id=fid)
    if not rows:
        raise FlowPlatformError(404, "Flow not found, not active, or not shared with you.")
    entry = platform_entry(rows[0])
    if entry is None:
        raise FlowPlatformError(422, "This flow has no Connected platform trigger: a platform cannot call it.")
    return CallableFlow(flow=rows[0], entry=entry)


async def start_platform_flow(
    db: AsyncSession,
    user: User,
    target: CallableFlow,
    *,
    document: Any,
    instructions: str,
    platform: str,
) -> FlowRun:
    """Create the run of *target* for *user*; the caller commits, then wakes the engine.

    The caller refuses first a flow that needs a model while AI is off.
    """
    from app.services.assignment_pause import FlowOwnerDeactivatedError
    from app.services.flow_runner import create_flow_run

    flow = target.flow
    try:
        return await create_flow_run(
            db,
            flow,
            trigger_type=PLATFORM_TRIGGER_TYPE,
            trigger_payload={
                "document": document,
                "instructions": instructions,
                "platform": platform,
            },
            trigger_context={
                "type": PLATFORM_TRIGGER_TYPE,
                "trigger_node_id": target.entry.get("id"),
                "triggered_by": str(user.id),
                "platform": platform,
            },
            user_id=user.id,
        )
    except FlowOwnerDeactivatedError:
        raise FlowPlatformError(409, "The owner of this flow is deactivated: its runs are paused.") from None


async def wait_for_run(db: AsyncSession, run_id: uuid.UUID, timeout_seconds: int) -> None:
    """Wait for the run's end; past *timeout_seconds* the run is stopped and committed."""
    from app.core.database import release_db_connection_before_loop
    from app.services.flow_runner import stop_flow_run

    deadline = time.monotonic() + timeout_seconds
    while True:
        await release_db_connection_before_loop(db)
        await asyncio.sleep(POLL_SECONDS)
        status = await db.scalar(select(FlowRun.status).where(FlowRun.id == run_id))
        if status not in FLOW_RUN_ACTIVE_STATUSES:
            return
        if time.monotonic() >= deadline:
            row = await db.get(FlowRun, run_id, with_for_update=True)
            if row is not None:
                await stop_flow_run(
                    db,
                    row,
                    step_error="The platform that started this run stopped waiting for it.",
                    command_reason="The platform call that started this run timed out.",
                )
                row.error = f"Stopped: the platform waited {timeout_seconds} seconds for it."
            await db.commit()
            return


async def run_result(db: AsyncSession, run_id: uuid.UUID) -> dict[str, Any]:
    """What the platform reads back: the run's status, its output once completed, or why it failed."""
    from app.services.flow_runner import final_step_output

    row = await db.get(FlowRun, run_id, populate_existing=True)
    if row is None:
        return {"run_id": str(run_id), "status": "unknown", "output": None, "error": "The run is gone."}
    output = None
    error = row.error or None
    if row.status == FLOW_RUN_STATUS_COMPLETED:
        output = await final_step_output(db, run_id)
        if not output.strip():
            output = None
            error = error or "The run completed with no output."
    elif row.status not in FLOW_RUN_ACTIVE_STATUSES and not error:
        error = f"The run ended {row.status}."
    return {"run_id": str(run_id), "flow_id": str(row.flow_id), "status": row.status, "output": output, "error": error}
