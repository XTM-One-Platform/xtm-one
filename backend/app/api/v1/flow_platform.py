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

"""The flows a connected platform calls: ``/api/v1/platform/flows`` (#4749).

An OpenCTI playbook step lists the flows it may offer (``GET``), runs one on
the data it holds (``POST /{flow_id}/runs``) and, when it did not wait, hears
of the run's end on the callback it named, or reads the run back
(``GET /runs/{run_id}``). The rules are
``services/flow_platform.py``; the caller is the platform's user (its JWT).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_agentic_ai_licensed
from app.core.database import get_db
from app.models.user import User
from app.services import flow_platform
from app.services.audit import log_audit
from app.services.flow_access import get_visible_run

router = APIRouter()


class PlatformFlow(BaseModel):
    id: str
    name: str
    description: str


class PlatformFlowList(BaseModel):
    flows: list[PlatformFlow]


class PlatformFlowCallback(BaseModel):
    #: A path on the calling platform, joined to the URL its registration gives.
    path: str = Field(min_length=1, max_length=flow_platform.MAX_CALLBACK_PATH)
    #: Sent back as is with the run's end: the platform's proof that the call is its own.
    token: str = Field(min_length=16, max_length=flow_platform.MAX_CALLBACK_TOKEN)


class PlatformFlowRunRequest(BaseModel):
    #: The JSON the flow receives as ``{{<trigger>.document}}``: an OpenCTI playbook's STIX bundle.
    document: Any = None
    #: Text the flow receives as ``{{<trigger>.instructions}}``.
    instructions: str = Field(default="", max_length=20_000)
    #: Wait for the run's end and answer its output; otherwise answer 202 with the run id at once.
    wait: bool = True
    #: How long to wait before the run is stopped; the flow run deadline at most.
    timeout_seconds: int | None = Field(default=None, ge=flow_platform.MIN_TIMEOUT_SECONDS)
    #: Post the run's end there instead of waiting: the answer is 202 at once.
    callback: PlatformFlowCallback | None = None


class PlatformFlowRunResult(BaseModel):
    run_id: str
    flow_id: str | None = None
    #: ``queued`` / ``running`` / ``waiting`` while active, then ``completed``, ``failed``, ``cancelled``.
    status: str
    #: The run's final output, uncut, once completed.
    output: str | None = None
    error: str | None = None


def _platform(request: Request) -> str:
    """The calling platform, as its client names itself (``X-Platform-Product``)."""
    name = (request.headers.get("x-platform-product") or "").strip().lower()
    return name[:64] or "unknown"


@router.get("/flows", response_model=PlatformFlowList)
async def list_platform_flows(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PlatformFlowList:
    """The active flows with a Connected platform trigger the caller may run."""
    flows = await flow_platform.callable_flows(db, user)
    return PlatformFlowList(
        flows=[PlatformFlow(id=str(f.flow.id), name=f.flow.name, description=f.description) for f in flows]
    )


@router.post(
    "/flows/{flow_id}/runs",
    response_model=PlatformFlowRunResult,
    responses={202: {"model": PlatformFlowRunResult}},
)
async def run_platform_flow(
    flow_id: str,
    body: PlatformFlowRunRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    _agentic_gate: None = Depends(require_agentic_ai_licensed),
) -> Any:
    """Run the flow on what the platform sends, as the caller.

    With ``wait`` (the default) the answer is the run's end: its status and
    final output, or why it failed; a run still going after
    ``timeout_seconds`` is stopped. Without it, 202 and the run id at once.
    With a ``callback``, 202 at once too, and the run's end is posted to the
    platform that signed the call (``flow_platform.deliver_callback``).
    """
    from app.services import orchestration_engine as engine
    from app.services.agentic_gate import refuse_ai_disabled
    from app.services.ai_state import is_ai_enabled
    from app.services.flow_triggers import flow_requires_ai

    try:
        target = await flow_platform.get_callable_flow(db, user, flow_id)
        # Per flow, like a manual run: a deterministic flow runs with AI off.
        if not await is_ai_enabled(db) and await flow_requires_ai(db, target.flow):
            refuse_ai_disabled()
        platform = _platform(request)
        callback = (
            flow_platform.platform_callback(
                getattr(user, "platform_issuer", None), body.callback.path, body.callback.token
            )
            if body.callback is not None
            else None
        )
        run = await flow_platform.start_platform_flow(
            db,
            user,
            target,
            document=body.document,
            instructions=body.instructions.strip(),
            platform=platform,
            callback=callback,
        )
    except flow_platform.FlowPlatformError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    flow = target.flow
    await log_audit(
        db,
        user=user,
        action="flow.run",
        entity_type="flow",
        entity_id=flow.id,
        entity_name=flow.name,
        summary=f"Ran flow '{flow.name}' from {platform}",
        details={"run_id": str(run.id), "platform": platform, "callback": callback is not None},
        request=request,
    )
    run_id = run.id
    await db.commit()
    await engine.notify_orchestration_wake()
    if not body.wait or callback is not None:
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=PlatformFlowRunResult(run_id=str(run_id), flow_id=str(flow.id), status=run.status).model_dump(),
        )
    await flow_platform.wait_for_run(db, run_id, flow_platform.clamp_timeout(body.timeout_seconds))
    return PlatformFlowRunResult(**await flow_platform.run_result(db, run_id))


@router.get("/flows/runs/{run_id}", response_model=PlatformFlowRunResult)
async def get_platform_flow_run(
    run_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PlatformFlowRunResult:
    """A run a platform started: its status, then its output or why it failed."""
    run = await get_visible_run(db, user, run_id)
    return PlatformFlowRunResult(**await flow_platform.run_result(db, uuid.UUID(str(run.id))))
