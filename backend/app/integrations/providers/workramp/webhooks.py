# SPDX-License-Identifier: Apache-2.0

"""WorkRamp webhook deliveries: the event types and how one is recognised.

WorkRamp posts one JSON object per event to the URL of a webhook
subscription (``elc-webhooks-intro`` for the enterprise, ``introduction-to-
webhooks`` for a Customer Academy): ``eventType``, ``timestamp`` (epoch
milliseconds) and ``user``, plus the content and its assignment for a
content event. An admin creates the subscription in WorkRamp (or through its
API) with the URL this integration shows. WorkRamp documents no signature
and no custom header, so that URL carries the integration's
``webhook_token`` (a secret the admin chooses) as ``?token=``; a delivery
without it, or on an integration with no token configured, is refused
(``api/v1/webhooks.py``). Without webhooks, a schedule on
``get_workramp_content_summary`` or the assignment lists is the polling
fallback.
"""

from __future__ import annotations

from typing import Any, TypeGuard

from app.core.security import timing_safe_header_eq

#: The extra-config key of the token every delivery must carry.
TOKEN_FIELD = "webhook_token"  # noqa: S105 - a config key, not a secret

#: The query parameter of the webhook URL that carries it.
TOKEN_PARAM = "token"  # noqa: S105 - a query parameter name, not a secret

#: Every event type the two webhook surfaces document (read 6 Dec 2026).
EVENT_TYPES: dict[str, str] = {
    # Enterprise (employee) learning.
    "assignmentCreated.guide": "WorkRamp guide assigned",
    "assignmentCompleted.guide": "WorkRamp guide completed",
    "assignmentProgress.guide": "WorkRamp guide progress",
    "assignmentCreated.path": "WorkRamp path assigned",
    "assignmentCompleted.path": "WorkRamp path completed",
    "assignmentProgress.path": "WorkRamp path progress",
    "assignmentCreated.challenge": "WorkRamp challenge assigned",
    "assignmentCompleted.challenge": "WorkRamp challenge completed",
    "assignmentProgress.challenge": "WorkRamp challenge progress",
    "assignmentCreated.resource": "WorkRamp resource assigned",
    "assignmentCompleted.resource": "WorkRamp resource completed",
    "assignmentCreated.scorm": "WorkRamp SCORM assigned",
    "assignmentCompleted.scorm": "WorkRamp SCORM completed",
    "assignmentProgress.scorm": "WorkRamp SCORM progress",
    "eventSession.attendee.created": "WorkRamp event attendee added",
    "eventSession.attendee.statusChanged": "WorkRamp event attendee status changed",
    "eventSession.attendee.deleted": "WorkRamp event attendee removed",
    "userCreated": "WorkRamp user created",
    "userDeleted": "WorkRamp user deleted",
    # Customer Academy.
    "userRegistration": "WorkRamp academy contact registered",
    "contentEnrollment.certification": "WorkRamp academy certification enrolment",
    "contentCompletion.certification": "WorkRamp academy certification completed",
    "contentEnrollment.guide": "WorkRamp academy guide enrolment",
    "contentCompletion.guide": "WorkRamp academy guide completed",
    "contentEnrollment.path": "WorkRamp academy path enrolment",
    "contentCompletion.path": "WorkRamp academy path completed",
    "contentEnrollment.resource": "WorkRamp academy resource enrolment",
    "contentCompletion.resource": "WorkRamp academy resource completed",
    "contentEnrollment.scorm": "WorkRamp academy SCORM enrolment",
    "contentCompletion.scorm": "WorkRamp academy SCORM completed",
}

#: Spellings a delivery may carry for a documented type (the academy reference
#: writes the resource enrolment ``contentEnrolmment.resource``).
_ALIASES: dict[str, str] = {"contentEnrolmment.resource": "contentEnrollment.resource"}


def canonical(event_type: str) -> str:
    """The documented event type a delivery's ``eventType`` names."""
    return _ALIASES.get(event_type, event_type)


def trigger_event(workramp_event: str) -> str:
    """The trigger event key of a WorkRamp event type: ``workramp_`` and its snake form.

    ``assignmentCompleted.guide`` -> ``workramp_assignment_completed_guide``:
    prefixed so no other provider's ``assignment_completed`` is selected by it.
    """
    out = []
    for i, ch in enumerate(canonical(workramp_event)):
        if ch == ".":
            out.append("_")
            continue
        if ch.isupper() and i:
            out.append("_")
        out.append(ch.lower())
    return f"workramp_{''.join(out)}"


#: The trigger event key of each WorkRamp event type.
TRIGGER_EVENTS: dict[str, str] = {event: trigger_event(event) for event in EVENT_TYPES}


def is_delivery(payload: object) -> TypeGuard[dict[str, Any]]:
    """A WorkRamp delivery: a known ``eventType``, a ``timestamp`` and a ``user`` object."""
    if not isinstance(payload, dict):
        return False
    event_type = payload.get("eventType")
    if not isinstance(event_type, str) or canonical(event_type) not in EVENT_TYPES:
        return False
    timestamp = payload.get("timestamp")
    if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
        return False
    return isinstance(payload.get("user"), dict)


def token_matches(presented: str, configured: str) -> bool:
    """Whether a delivery's token is the integration's, in constant time.

    Empty on either side never matches.
    """
    return bool(presented) and bool(configured) and timing_safe_header_eq(presented, configured)
