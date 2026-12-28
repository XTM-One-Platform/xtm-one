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

"""The recorded inbound webhook calls, for the audit logs page (administrators only)."""

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.api.v1.audit_logs import _parse_iso_datetime, filter_values
from app.core.database import get_db
from app.models.user import User
from app.services import webhook_call_views
from app.services.webhook_call_store import CallsUnavailableError

router = APIRouter()

#: The most called addresses the senders tab lists; ``senders_total`` counts them all.
MAX_SENDERS = 1_000


class WebhookCallRun(BaseModel):
    """A run the call started: ``flow_id`` for a run of a flow."""

    id: str
    kind: Literal["assignment", "flow"]
    name: str | None
    flow_id: str | None


class WebhookCallObject(BaseModel):
    """An integration, agent account, chat bot, agent, assignment, flow, signal source or conversation."""

    #: One of ``webhook_deliveries.REACHED_KINDS``.
    kind: str
    id: str
    #: Its name now, or the one it had at the time of the call once ``deleted``.
    name: str
    #: What the page of a signal source is opened by.
    source_key: str | None
    deleted: bool


class WebhookCallReachedObject(WebhookCallObject):
    """An object the call reached, with what became of the call there."""

    outcome: str
    reason_code: str
    #: The runs it started.
    runs: list[str]
    #: How many of the calls counted in the row reached it.
    calls: int


class WebhookCallReached(BaseModel):
    objects: list[WebhookCallReachedObject]
    #: More objects were reached than are listed.
    cut: bool


class WebhookCall(BaseModel):
    """One call, or one hour of verified calls that are only counted (``id`` null, ``count`` of them)."""

    id: str | None
    at: str
    route: str
    target: str
    target_name: str | None
    provider: str
    provider_name: str
    event: str
    address: str | None
    #: Calls of many senders and targets counted together, past the counters of an hour.
    others: bool
    user_agent: str
    size: int | None
    verdict: str
    proofs: list[str]
    #: Why it was refused, failed or started nothing (``webhook_deliveries.REASON_CODES``), empty otherwise.
    reason_code: str
    #: The platform's own words on a sender it could not authenticate, in English.
    reason: str
    outcome: str
    #: Every run started; ``run_links`` leaves out those deleted since.
    runs: list[str]
    run_links: list[WebhookCallRun]
    #: Empty on a counted row, and on a call recorded before they were kept.
    method: str
    #: The address called, every query value and secret path part masked.
    url: str
    #: Null when it was not recorded.
    reached: WebhookCallReached | None
    count: int
    window_seconds: int | None


class WebhookCallProvider(BaseModel):
    provider: str
    name: str
    count: int


class WebhookCallTarget(BaseModel):
    target: str
    name: str | None
    count: int


class WebhookCallReachedChoice(WebhookCallObject):
    """An object calls of the period reached, to filter on (``reached=kind:id``)."""

    count: int


class WebhookCallSender(BaseModel):
    """The calls of one sender address; ``others`` for those past the counters of an hour."""

    address: str | None
    others: bool
    total: int
    verified: int
    unverified: int
    refused: int
    url_check: int


class WebhookCallsResponse(BaseModel):
    since: str
    until: str
    #: The counts are per hour: they start with the hour ``since`` falls in.
    counts_since: str
    #: The audit log retention, which the calls follow.
    retention_days: int
    max_rows_per_hour: int
    calls: list[WebhookCall]
    total: int
    verdicts: dict[str, int]
    outcomes: dict[str, int]
    providers: list[WebhookCallProvider]
    targets: list[WebhookCallTarget]
    reached: list[WebhookCallReachedChoice]
    senders: list[WebhookCallSender]
    senders_total: int
    #: Calls with no row of their own: past ``max_rows_per_hour`` of their kind.
    left_out: int
    not_attributed: int
    not_recorded: int


@router.get("", response_model=WebhookCallsResponse)
async def list_webhook_calls(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    date_from: str | None = Query(None, description="ISO-8601 start (default: 24 hours before the end)"),
    date_to: str | None = Query(None, description="ISO-8601 end (default: now)"),
    provider: str | None = Query(None, description="Providers, comma-separated"),
    target: str | None = Query(None, description="Targets (kind:id), comma-separated"),
    verdict: str | None = Query(None, description="verified, unverified, refused or url_check, comma-separated"),
    outcome: str | None = Query(None, description="Outcomes, comma-separated"),
    address: str | None = Query(None, description="Sender IP addresses, comma-separated"),
    reached: str | None = Query(None, description="Objects the call reached (kind:id), comma-separated"),
    search: str | None = Query(None, max_length=45, description="A part of the sender IP address"),
    run_id: str | None = Query(None, description="The call that started this run"),
    call_id: str | None = Query(None, description="One call"),
    sort: Literal["time", "address", "verdict", "outcome", "provider"] = Query("time"),
    direction: Literal["asc", "desc"] = Query("desc"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    senders: int = Query(100, ge=0, le=MAX_SENDERS, description="How many sender addresses to list"),
) -> dict[str, Any]:
    """The inbound webhook calls, newest first, and their counts per verdict, outcome and sender address."""
    try:
        wanted = webhook_call_views.checked_filter(
            since=_parse_iso_datetime(date_from, label="date_from") if date_from else None,
            until=_parse_iso_datetime(date_to, label="date_to") if date_to else None,
            providers=tuple(filter_values(provider)),
            targets=tuple(filter_values(target)),
            verdicts=filter_values(verdict),
            outcomes=filter_values(outcome),
            addresses=filter_values(address),
            reached=filter_values(reached),
            address_part=(search or "").strip().lower(),
            run_id=run_id or "",
            call_id=call_id or "",
        )
        return await webhook_call_views.read(
            db, wanted, limit=limit, offset=offset, senders=senders, sort=sort, descending=direction == "desc"
        )
    except webhook_call_views.InvalidCallFilterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except CallsUnavailableError:
        # A code: the page then shows its error state, where a bare 503 reads as the whole platform being down.
        raise HTTPException(
            status_code=503,
            detail={"code": "webhook_calls_unavailable", "message": "The webhook calls cannot be read right now"},
        ) from None
