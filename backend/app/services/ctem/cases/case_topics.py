# SPDX-License-Identifier: Apache-2.0

"""The events a case raises and what they carry."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.models.ctem_case import CtemCase
from app.services.ctem.core import clock
from app.services.ctem.scoping import loop_requests, pending_events

#: The platform events a case raises (registered in ``platform_events.PLATFORM_EVENTS``).
CASE_OPENED = "ctem_case.opened"


CASE_REOPENED = "ctem_case.reopened"


CASE_RESOLVED = "ctem_case.resolved"


CASE_SLA_BREACHED = "ctem_case.sla_breached"


CASE_STALLED = "ctem_case.stalled"


#: A retarget flagged open decisions filed for the old fixed version (#3882): the case's run refiles them.
CASE_RETARGETED = "ctem_case.retargeted"


#: An open post-quantum readiness case covers a requirement whose deadline is at risk or passed (#3975).
CASE_DEADLINE_AT_RISK = "ctem_case.deadline_at_risk"


#: A case changed owner (#4053): a person (Start, a reassignment) or the fleet that runs it.
CASE_OWNER_CHANGED = "ctem_case.owner_changed"


#: ``owner_kind`` of :data:`CASE_OWNER_CHANGED`: the person owning the case, or the fleet running it.
OWNER_KIND_PERSON = "person"


OWNER_KIND_FLEET = "fleet"


CASE_EVENTS: tuple[str, ...] = (
    CASE_OPENED,
    CASE_REOPENED,
    CASE_RESOLVED,
    CASE_SLA_BREACHED,
    CASE_STALLED,
    CASE_RETARGETED,
    CASE_DEADLINE_AT_RISK,
    CASE_OWNER_CHANGED,
    loop_requests.CASE_RESCOPE_REQUESTED,
    loop_requests.CASE_CHECK_REQUESTED,
)


def opened_data(case: CtemCase) -> dict[str, Any]:
    """The payload of ``ctem_case.opened``: :func:`case_data` dated at the case's creation.

    The event is raised after the writer's commit, which can come long after the case was
    written (a long source read, the scheduled backfill): ``occurred_at`` stays the creation time
    (ctem-case-opened-event-backfill-delay), the dispatch time is the run's own ``triggered_at``.
    """
    created = clock.as_utc(getattr(case, "created_at", None)) or clock.as_utc(getattr(case, "state_since", None))
    data = pending_events.case_data(case)
    if created is not None:
        data["occurred_at"] = created.isoformat()
    return data


#: The stable event id of a case event, shared with the case store (``ctem_cases_store``).
case_event_id = pending_events.event_id_of


def queue_retargeted(
    events: pending_events.PendingEvents | None, case: CtemCase, *, old: str | None, new: str | None, flagged: list[Any]
) -> bool:
    """Queue ``ctem_case.retargeted`` when a retarget flagged open decisions of *case* (#3882); whether queued.

    The flag alone (#3484) left the stale decision open until someone noticed: the event starts the
    case's run, which cancels each flagged decision and files it again for *new*. No flagged
    decision, no event; the id is one per case and new version, so a replayed retarget raises none.
    """
    if events is None or not flagged or not new:
        return False
    data = pending_events.case_data(case)
    data["from_version"] = old or None
    data["to_version"] = new
    data["decision_ids"] = sorted(str(getattr(item, "id", "")) for item in flagged if getattr(item, "id", None))
    events.add(CASE_RETARGETED, data, pending_events.event_id_of(CASE_RETARGETED, case, new))
    return True


def queue_owner_changed(
    events: pending_events.PendingEvents | None,
    case: CtemCase,
    *,
    from_owner: str | None,
    to_owner: str | None,
    owner_kind: str,
    at: datetime,
    owner_fleet: str | None = None,
    from_team: str | None = None,
    to_team: str | None = None,
) -> bool:
    """Queue ``ctem_case.owner_changed`` for *case* (#4053); whether queued.

    Nothing when *events* is None or the owner and its team are written unchanged. The id is one
    per case, kind, change and time, so a replayed publish of the same write is one delivery.
    *owner_fleet* stamps the new owning fleet of a fleet switch (a person change is stamped
    with the case's current fleet at publish, ``case_routing.stamp_owners``). A person change
    carries ``from_team`` / ``to_team`` (#5246): the platform group owning the case before and after;
    a team owner has no person (#5271), so ``from_owner`` / ``to_owner`` are then ``None``.
    """
    same_team = (from_team or None) == (to_team or None)
    if events is None or ((from_owner or None) == (to_owner or None) and same_team):
        return False
    data = pending_events.case_data(case)
    data["from_owner"] = from_owner or None
    data["to_owner"] = to_owner or None
    data["owner_kind"] = owner_kind
    if owner_kind == OWNER_KIND_PERSON:
        data["from_team"] = from_team or None
        data["to_team"] = to_team or None
    if owner_fleet:
        data["owner_fleet"] = owner_fleet
    marker = f"{owner_kind}\n{from_owner or ''}\n{to_owner or ''}\n{at.isoformat()}"
    if not same_team:
        marker += f"\n{from_team or ''}\n{to_team or ''}"
    events.add(CASE_OWNER_CHANGED, data, pending_events.event_id_of(CASE_OWNER_CHANGED, case, marker))
    return True
