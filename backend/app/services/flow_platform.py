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

A platform that does not wait names a **callback** instead: a path on itself
and a token it minted for this one call. Whatever way the run ends (completed,
failed, cancelled, stopped, abandoned), ``queue_platform_callback`` queues a
durable delivery in the same transaction as the terminal status, and the
``flow_platform_callback`` execution posts the run's result, with the token,
to that path on the platform that signed the call - the URL its registration
gives (``platform_identity``), never a URL the caller sends - retrying a
platform that cannot be reached. The ``document`` the run was given goes back
with it: the platform keeps no copy while the run goes on.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.models.flow import FLOW_STATUS_ACTIVE, Flow
from app.models.flow_run import (FLOW_RUN_ACTIVE_STATUSES,
                                 FLOW_RUN_STATUS_COMPLETED, FlowRun)
from app.models.user import User
from app.services.flow_catalog import PLATFORM_TRIGGER_KIND
from app.services.flow_runner import find_trigger_nodes
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The run's ``trigger_type`` (``trigger.<type>`` is the node the walker starts from).
PLATFORM_TRIGGER_TYPE = PLATFORM_TRIGGER_KIND.removeprefix("trigger.")
#: How long a call waits for its run by default, and the floor of the setting;
#: the ceiling is the flow run deadline (``settings.flow_run_timeout_seconds``).
DEFAULT_TIMEOUT_SECONDS = 600
MIN_TIMEOUT_SECONDS = 10
#: How often a waiting call reads its run's status.
POLL_SECONDS = 2.0

#: The execution that posts a run's end back to its platform.
CALLBACK_ADAPTER = "flow_platform_callback"
#: Deliveries tried before giving up, and how long the whole delivery may take.
CALLBACK_MAX_ATTEMPTS = 8
CALLBACK_DEADLINE = timedelta(days=1)
#: One delivery's HTTP timeout, and the backoff between two (doubling, capped).
CALLBACK_TIMEOUT_SECONDS = 60.0
CALLBACK_BACKOFF_SECONDS = 30.0
CALLBACK_MAX_BACKOFF_SECONDS = 1800.0
MAX_CALLBACK_PATH = 512
MAX_CALLBACK_TOKEN = 8192
#: A path on the platform: plain segments only, no query, no dot segment.
_CALLBACK_PATH = re.compile(r"^(/[A-Za-z0-9_~\-][A-Za-z0-9._~\-]*)+$")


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


def callback_path_error(path: str) -> str | None:
    """Why *path* cannot be a callback path, or ``None``."""
    if len(path) > MAX_CALLBACK_PATH:
        return f"The callback path is longer than {MAX_CALLBACK_PATH} characters."
    if not _CALLBACK_PATH.fullmatch(path) or any(part in (".", "..") for part in path.split("/")):
        return "The callback path must be a plain path on the platform, such as /playbook/callback."
    return None


def platform_callback(issuer: str | None, path: str, token: str) -> dict[str, str]:
    """The ``callback`` a run keeps: the platform that signed the call, the path, the token encrypted.

    Raises ``FlowPlatformError`` (422) when the call was not signed by a
    registered platform or the path is not a plain one.
    """
    from app.core.security import encrypt_value

    if not issuer:
        raise FlowPlatformError(422, "A callback needs a call signed by a connected platform.")
    error = callback_path_error(path)
    if error:
        raise FlowPlatformError(422, error)
    return {"issuer": issuer, "path": path, "token": encrypt_value(token)}


async def start_platform_flow(
    db: AsyncSession,
    user: User,
    target: CallableFlow,
    *,
    document: Any,
    instructions: str,
    platform: str,
    callback: dict[str, str] | None = None,
) -> FlowRun:
    """Create the run of *target* for *user*; the caller commits, then wakes the engine.

    The caller refuses first a flow that needs a model while AI is off.
    *callback* (``platform_callback``) is where its end is posted back.
    """
    from app.services.assignment_pause import FlowOwnerDeactivatedError
    from app.services.flow_runner import create_flow_run

    flow = target.flow
    trigger_context: dict[str, Any] = {
        "type": PLATFORM_TRIGGER_TYPE,
        "trigger_node_id": target.entry.get("id"),
        "triggered_by": str(user.id),
        "platform": platform,
    }
    if callback:
        trigger_context["callback"] = callback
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
            trigger_context=trigger_context,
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


async def queue_platform_callback(db: AsyncSession, run: FlowRun) -> None:
    """Queue the delivery of *run*'s end to the platform that asked for it.

    Called on every path that ends a run, in its transaction, so the delivery
    exists exactly when the terminal status does; a no-op for a run with no
    callback. Once per run (the execution's ``dedup_key``). Never raises: a
    delivery that cannot be queued must not undo the run's own end.
    """
    if run.trigger_type != PLATFORM_TRIGGER_TYPE or not (run.trigger_context or {}).get("callback"):
        return
    from app.services import orchestration_engine as engine

    try:
        async with db.begin_nested():
            await engine.create_execution(
                db,
                adapter=CALLBACK_ADAPTER,
                # Not ``run_id``: ``cancel_executions_for_runs`` cancels what
                # names a run that way, and a stopped run's delivery must go.
                payload={"flow_run_id": str(run.id)},
                deadline_at=datetime.now(UTC) + CALLBACK_DEADLINE,
                dedup_key=f"{CALLBACK_ADAPTER}:{run.id}",
                max_attempts=CALLBACK_MAX_ATTEMPTS,
            )
    except Exception:
        logger.exception("Flow run %s: could not queue the callback to its platform", run.id)


@dataclass(frozen=True)
class CallbackDelivery:
    #: ``delivered``, ``retry`` (the platform could not take it now) or ``refused`` (never will).
    outcome: str
    error: str | None = None


def callback_backoff_seconds(attempt: int) -> float:
    """The wait before delivery *attempt* + 1: doubling from 30 seconds, 30 minutes at most."""
    return float(min(CALLBACK_BACKOFF_SECONDS * 2.0 ** max(attempt - 1, 0), CALLBACK_MAX_BACKOFF_SECONDS))


async def deliver_callback(db: AsyncSession, run_id: uuid.UUID) -> CallbackDelivery:
    """Post *run_id*'s end to the platform that started it, with the token it gave.

    The URL is the platform's own (its active registration, found from the
    issuer that signed the call) joined with the path it named. A 2xx is
    delivered; a 4xx other than 408 and 429 is refused (a used or expired
    token stays refused); anything else, the platform unreachable included,
    is tried again.
    """
    import httpx
    from app.core.platform_identity import platform_for_issuer
    from app.core.security import decrypt_value
    from app.core.utils import format_exception_message

    run = await db.get(FlowRun, run_id)
    if run is None:
        return CallbackDelivery("refused", "The run is gone.")
    callback = (run.trigger_context or {}).get("callback") or {}
    issuer, path, sealed = callback.get("issuer"), callback.get("path"), callback.get("token")
    if not issuer or not path or not sealed or callback_path_error(str(path)):
        return CallbackDelivery("refused", "The run has no usable callback.")
    platform = await platform_for_issuer(db, str(issuer))
    if platform is None:
        return CallbackDelivery("retry", "The platform that started the run is not registered and active.")
    try:
        token = decrypt_value(str(sealed))
    except Exception:
        return CallbackDelivery("refused", "The callback token cannot be read.")
    result = await run_result(db, run_id)
    # The document goes back too: the platform keeps no copy while the run
    # goes on, and continues with it when the output is not what it needs.
    body: dict[str, Any] = {"token": token, **result, "document": (run.trigger_payload or {}).get("document")}
    url = f"{platform.reach_url}{path}"
    try:
        async with httpx.AsyncClient(timeout=CALLBACK_TIMEOUT_SECONDS, follow_redirects=False) as client:
            response = await client.post(url, json=body, headers={"X-Platform-Product": "xtm-one"})
    except httpx.HTTPError as exc:
        return CallbackDelivery("retry", f"The platform could not be reached: {format_exception_message(exc)}")
    if 200 <= response.status_code < 300:
        return CallbackDelivery("delivered")
    error = f"The platform answered HTTP {response.status_code}."
    if 400 <= response.status_code < 500 and response.status_code not in (408, 429):
        return CallbackDelivery("refused", error)
    return CallbackDelivery("retry", error)
