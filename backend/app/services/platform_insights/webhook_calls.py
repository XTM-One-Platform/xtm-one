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

"""``query_webhook_calls``: who called the platform's webhooks, read by an administrator's agent.

The reading of Audit logs > Webhook calls (``webhook_call_views``). Refused to
anyone but an administrator's agent: a call belongs to no user, and its record
holds the sender's address. The rows carry words their sender chose (the user
agent, the event name), so they are served as untrusted content.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import webhook_call_views
from app.services.content_safety import wrap_untrusted
from app.services.platform_insights.scope import InsightRefusedError, InsightScope, as_list, parse_instant
from app.services.webhook_call_store import CallsUnavailableError

MAX_LIMIT = 200
DEFAULT_LIMIT = 50
MAX_SENDERS = 50
MAX_REACHED = 50

#: The action the read itself is audited under.
AUDIT_READ_ACTION = "inspect_webhook_calls"


async def query_webhook_calls(db: AsyncSession, scope: InsightScope, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.builtin_tools.traces import audit_read_once

    if not scope.platform:
        raise InsightRefusedError("Error: the webhook calls are read by an administrator's agent only.")
    try:
        limit = max(1, min(int(args.get("limit") or DEFAULT_LIMIT), MAX_LIMIT))
        offset = max(0, int(args.get("offset") or 0))
    except (TypeError, ValueError):
        raise InsightRefusedError("Error: limit and offset must be whole numbers.") from None
    filters = {
        name: as_list(args.get(name)) for name in ("provider", "target", "reached", "verdict", "outcome", "address")
    }
    try:
        wanted = webhook_call_views.checked_filter(
            since=parse_instant(args.get("date_from"), label="date_from"),
            until=parse_instant(args.get("date_to"), label="date_to"),
            providers=tuple(filters["provider"]),
            targets=tuple(filters["target"]),
            verdicts=filters["verdict"],
            outcomes=filters["outcome"],
            addresses=filters["address"],
            reached=filters["reached"],
            run_id=str(args.get("run_id") or "").strip(),
            call_id=str(args.get("call_id") or "").strip(),
        )
    except webhook_call_views.InvalidCallFilterError as exc:
        raise InsightRefusedError(f"Error: {exc}") from None
    named = {name: args.get(name) for name in ("date_from", "date_to", "run_id", "call_id") if args.get(name)}
    await audit_read_once(
        db,
        scope.user,
        action=AUDIT_READ_ACTION,
        entity_type="webhook_call",
        entity_id=None,
        summary="Read the webhook calls through an agent",
        details={"filters": {**{name: values for name, values in filters.items() if values}, **named}},
    )
    try:
        result = await webhook_call_views.read(db, wanted, limit=limit, offset=offset, senders=MAX_SENDERS)
    except CallsUnavailableError:
        raise InsightRefusedError(
            "Error: the webhook calls cannot be read right now (the database does not answer). This is not an empty list."
        ) from None
    rows = result.pop("calls")
    result.pop("targets")
    # The objects the calls reached, with the ids to filter on: names people chose, served with the calls.
    reached = result.pop("reached")[:MAX_REACHED]
    caveats = [
        "The counts are per hour and start at counts_since; a row with a count above 1 is one hour of verified "
        "calls that started nothing.",
        "reached is null on the calls recorded before it was kept: they are never found by the reached filter.",
    ]
    if len(wanted.reached) > 1:
        caveats.append("With several objects in reached, the count of an hourly row is the most it can be.")
    if result["left_out"]:
        caveats.append(f"{result['left_out']} calls are counted without a row of their own (past max_rows_per_hour).")
    if result["not_attributed"]:
        caveats.append(
            f"{result['not_attributed']} calls could not be matched with the filters: too many distinct senders "
            "in one hour."
        )
    if result["not_recorded"]:
        caveats.append(f"{result['not_recorded']} calls were not recorded at all.")
    next_offset = offset + len(rows)
    return {
        **scope.header(),
        **result,
        "next_offset": next_offset if next_offset < result["total"] else None,
        "caveats": caveats,
        "calls": wrap_untrusted(json.dumps(rows, ensure_ascii=False), "inbound webhook calls"),
        "reached": wrap_untrusted(json.dumps(reached, ensure_ascii=False), "objects the webhook calls reached"),
    }
