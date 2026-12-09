# SPDX-License-Identifier: Apache-2.0

"""LearnWorlds webhook deliveries: the event types, how one is recognised and verified.

A LearnWorlds school posts one JSON object per event to each webhook URL its
admin adds under Settings > Developers > Webhooks: ``version``, ``type``
(``enrolledFreeCourse``, ``courseCompleted``...), ``trigger``, ``school_id`` and
``data``. Every delivery carries the pre-shared ``Learnworlds-Webhook-Signature``
header, ``v1=`` and the school's webhook signature, shown on the same screen.
The admin pastes that signature in the integration's ``webhook_signature_secret``
field; a delivery whose header does not match it, or any delivery to an
integration with no signature configured, is refused (401) and counted
(``api/v1/webhooks.py``). LearnWorlds documents no body HMAC: the header is
a shared secret, compared in constant time, so the webhook URL must be HTTPS.
"""

from __future__ import annotations

from typing import Any, TypeGuard

from app.core.metrics import get_or_create_counter
from app.core.security import timing_safe_header_eq

#: The extra-config key of the school's webhook signature.
SIGNATURE_FIELD = "webhook_signature_secret"

#: The header every delivery carries.
SIGNATURE_HEADER = "Learnworlds-Webhook-Signature"

#: The version prefix of the header value.
_SIGNATURE_PREFIX = "v1="

#: Every webhook event type the API reference documents (read 6 Dec 2026).
EVENT_TYPES: dict[str, str] = {
    "userUpdated": "LearnWorlds user signed up or updated",
    "productBought": "LearnWorlds product bought",
    "enrolledFreeCourse": "LearnWorlds user enrolled in a free course",
    "userUnenrolledFromProduct": "LearnWorlds user unenrolled",
    "leadCreated": "LearnWorlds email lead captured",
    "awardedCertificate": "LearnWorlds certificate awarded",
    "courseCompleted": "LearnWorlds course completed",
    "learningProgramCompleted": "LearnWorlds learning program completed",
    "paymentCreated": "LearnWorlds payment made",
    "subscriptionPaymentPlanBought": "LearnWorlds subscription or installment paid",
    "subscriptionPaymentPlanCanceled": "LearnWorlds subscription or installment canceled",
    "subscriptionTrialStarted": "LearnWorlds subscription trial started",
    "subscriptionTrialWillEnd": "LearnWorlds subscription trial ends in three days",
    "subscriptionUpdated": "LearnWorlds subscription updated",
    "previewedFree": "LearnWorlds free section previewed",
    "userTagAdded": "LearnWorlds tags added to a user",
    "userTagDeleted": "LearnWorlds tags removed from a user",
}

#: Deliveries refused at the gate, by reason: a wrong or missing signature is
#: what a forged or misconfigured sender looks like from the outside.
refused_deliveries = get_or_create_counter(
    "learnworlds_webhook_refused_total",
    "LearnWorlds webhook deliveries refused (401)",
    ["reason"],
)


def trigger_event(learnworlds_type: str) -> str:
    """The trigger event key of a LearnWorlds event type: ``learnworlds_`` and its snake form.

    ``enrolledFreeCourse`` -> ``learnworlds_enrolled_free_course``: prefixed so
    no other provider's ``course_completed`` is selected by it.
    """
    out = []
    for i, ch in enumerate(learnworlds_type):
        if ch.isupper() and i:
            out.append("_")
        out.append(ch.lower())
    return f"learnworlds_{''.join(out)}"


#: The trigger event key of each LearnWorlds event type.
TRIGGER_EVENTS: dict[str, str] = {event: trigger_event(event) for event in EVENT_TYPES}


def is_delivery(payload: object) -> TypeGuard[dict[str, Any]]:
    """A LearnWorlds delivery: a known ``type``, a ``school_id`` and a ``data`` object."""
    if not isinstance(payload, dict):
        return False
    event_type = payload.get("type")
    if not isinstance(event_type, str) or event_type not in EVENT_TYPES:
        return False
    if not isinstance(payload.get("school_id"), str):
        return False
    return isinstance(payload.get("data"), dict)


def _bare(signature: str) -> str:
    value = signature.strip()
    if value.lower().startswith(_SIGNATURE_PREFIX):
        value = value[len(_SIGNATURE_PREFIX) :]
    return value.strip()


def signature_matches(presented: str | None, configured: str | None) -> bool:
    """Whether a delivery's header names the school's signature, in constant time.

    The ``v1=`` prefix is optional on both sides (the admin may paste the
    header value as shown). Empty on either side never matches.
    """
    if not presented or not configured:
        return False
    sent, kept = _bare(presented), _bare(configured)
    return bool(sent) and bool(kept) and timing_safe_header_eq(sent, kept)
