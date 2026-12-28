# SPDX-License-Identifier: Apache-2.0

"""NodeZero Tripwires Webhook deliveries (#6849): the token check and the event key.

The NodeZero Portal posts one JSON event per tripwire alert, with the headers the administrator adds and
nothing signed: ``X-NodeZero-Webhook-Token`` carries the integration's webhook secret. The package registers it
as a token sender (``integrations/webhook_senders``), which the webhook routes compare and scrub.

The vendor says a test alert is labelled as a test in the event and documents no body. The label is looked
for by the name its API gives it (``is_test``), wherever it sits. A body that does not carry it is its own
event, never announced as a real alert.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

TOKEN_HEADER = "X-NodeZero-Webhook-Token"  # noqa: S105 - a header name, not a secret

ALERT, TEST, UNLABELLED = "nodezero_tripwire_alert", "nodezero_tripwire_test", "nodezero_tripwire_unlabelled"
_LABEL = "is_test"


def _labels(value: Any) -> list[bool]:
    """Every test label *value* carries, at any depth (iterative: the body is the sender's)."""
    found: list[bool] = []
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, Mapping):
            if isinstance(item.get(_LABEL), bool):
                found.append(item[_LABEL])
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return found


def event_key(payload: object) -> str:
    """The event of a delivery: a test as soon as one label says so, a real alert only when one says it is not."""
    labels = _labels(payload)
    if not labels:
        return UNLABELLED
    return TEST if any(labels) else ALERT
