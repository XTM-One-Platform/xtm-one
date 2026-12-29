# SPDX-License-Identifier: Apache-2.0

"""Recording a ticket on a case."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_status
from app.services.ctem.cases import cases as rules
from app.services.ctem.core.case_tickets import keep_listed
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events

#: What a ticket reference's status may say, mapped from the ITSM's own workflow by the writer.
TICKET_STATUSES: tuple[str, ...] = ("open", "in_progress", "done", "cancelled")


#: Where a synced ticket stands against its case (#917): written by ``services/ctem/ticketing/ticketing.py``.
TICKET_SYNC_STATES: tuple[str, ...] = ("linked", "in_sync", "out_of_date", "error")


def record_ticket(
    db: AsyncSession,
    case: CtemCase,
    *,
    integration: str,
    key: str,
    url: str | None = None,
    status: str = "open",
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    sync: dict[str, Any] | None = None,
    gated: bool = False,
) -> CtemCase:
    """Write or update a ticket reference on *case* (#891).

    A ticket in flight moves an open case to ``remediating``; a ticket done on a
    case with a re-test plan moves it to ``validating`` (#1503). One entry per
    ``(integration, key)``: a second write of the same ticket updates its status
    and url in place, so a rerun never lists a ticket twice. The case closes on
    proof (a validation reference), not on a ticket. The caller commits.

    *sync* (#917) is the sync record of a ticket the sync layer manages:
    ``{state, since, error, fix, provider, correlation, external_status}``; it
    replaces the stored one and alone never raises a ``ticket`` event.

    *gated* (#4974): the case waits on an open gate (``ctem_gate_order.waits_on_gate``); the
    ``ticket`` event is still written, the case stays in ``waiting_decision``.
    """
    integration = (integration or "").strip()[:80]
    key = (key or "").strip()[:120]
    if not integration or not key:
        raise rules.CaseRuleError("a ticket reference needs its integration and its key")
    if status not in TICKET_STATUSES:
        raise rules.CaseRuleError(f"unknown ticket status {status!r}: one of {', '.join(TICKET_STATUSES)}")
    now = now or datetime.now(UTC)
    entry: dict[str, Any] = {
        "integration": integration,
        "key": key,
        "url": (url or "").strip()[:500] or None,
        "status": status,
        "at": now.isoformat(),
    }
    if sync is not None:
        state = sync.get("state")
        if state not in TICKET_SYNC_STATES:
            raise rules.CaseRuleError(f"unknown ticket sync state {state!r}: one of {', '.join(TICKET_SYNC_STATES)}")
        entry["sync"] = {k: v for k, v in sync.items() if v not in (None, "")}
    tickets = [dict(t) for t in (case.tickets or [])]
    previous = next((t for t in tickets if (t.get("integration"), t.get("key")) == (integration, key)), None)
    if previous is not None:
        # A new link alone (#3924: a Jira link moved from the API gateway to the site) is
        # written in place, never a ``ticket`` event: the ticket did not move.
        same_status = previous.get("status") == status
        if "sync" not in entry and previous.get("sync"):
            entry["sync"] = previous["sync"]
        entry["url"] = entry["url"] or previous.get("url")
        if same_status and entry.get("sync") == previous.get("sync") and entry["url"] == previous.get("url"):
            return case
        if same_status:
            entry["at"] = previous.get("at", entry["at"])
            case.tickets = keep_listed([entry if t is previous else t for t in tickets], written=entry)
            return case
        tickets = [entry if t is previous else t for t in tickets]
    else:
        tickets.append(entry)
    case.tickets = keep_listed(tickets, written=entry)
    db.add(
        case_events.case_event(
            case.id,
            actor,
            "ticket",
            now,
            from_value=previous.get("status") if previous else None,
            to_value=status,
            evidence=f"{integration}:{key}",
        )
    )
    moved = case_status.after_ticket(
        case, now, status=status, actor=actor, evidence=f"{integration}:{key}", gated=gated
    )
    if moved is not None:
        db.add(moved)
    return case
