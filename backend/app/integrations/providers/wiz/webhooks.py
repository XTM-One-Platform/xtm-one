# SPDX-License-Identifier: Apache-2.0

"""Wiz Automation Rule deliveries (#3925 S3): the token check and the event key.

A Wiz Automation Rule posts to a webhook integration (Settings > Integrations >
Webhook) whose body is a template; the default templates nest the Wiz object
under ``issue``, ``vulnerabilityFinding`` or ``secretFinding`` beside
``resource`` and ``trigger`` (``trigger.type``: ``Created``, ``Updated``,
``Resolved``, ``Reopened``...). Wiz authenticates a webhook with custom headers:
the administrator adds ``X-Wiz-Webhook-Token`` carrying the integration's
webhook secret, compared in constant time like OpenAEV's static token.

The event key is ``wiz_<object>_<trigger>`` (``wiz_issue_created``,
``wiz_vulnerability_finding_resolved``), so a trigger selection and the CTEM
listener table match on one flat key. A body with no Wiz object names no event.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

TOKEN_HEADER = "X-Wiz-Webhook-Token"  # noqa: S105 - a header name, not a secret

#: The body key of each Wiz object a template may carry, and its event key part.
OBJECT_KEYS: tuple[tuple[str, str], ...] = (
    ("issue", "issue"),
    ("vulnerabilityFinding", "vulnerability_finding"),
    ("secretFinding", "secret_finding"),
    ("configurationFinding", "configuration_finding"),
    ("resource", "resource"),
)
#: The trigger types that close what the object opened (the finding or issue is gone).
CLOSING_TRIGGERS: frozenset[str] = frozenset({"resolved", "rejected", "deleted"})

_NON_WORD = re.compile(r"[^a-z0-9]+")


def _snake(value: object) -> str:
    return _NON_WORD.sub("_", str(value or "").strip().lower()).strip("_")


def wiz_object(payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """The event key part and body of the Wiz object a delivery carries, ``("", {})`` when none.

    ``resource`` counts only alone: beside an issue or a finding it is that object's subject.
    """
    for key, part in OBJECT_KEYS:
        body = payload.get(key)
        if isinstance(body, dict) and body:
            return part, body
    return "", {}


def trigger_type(payload: Mapping[str, Any]) -> str:
    """The delivery's trigger in snake case (``created``, ``resolved``), ``""`` when absent."""
    trigger = payload.get("trigger")
    if isinstance(trigger, dict):
        return _snake(trigger.get("type") or trigger.get("action"))
    return _snake(trigger) if isinstance(trigger, str) else ""


def event_key(payload: Mapping[str, Any]) -> str:
    """``wiz_<object>_<trigger>``; ``wiz_<object>`` with no trigger; ``""`` for a body with no Wiz object."""
    part, _ = wiz_object(payload)
    if not part:
        return ""
    trigger = trigger_type(payload)
    return f"wiz_{part}_{trigger}" if trigger else f"wiz_{part}"


def is_wiz_delivery(headers: Mapping[str, str] | Any, payload: object) -> bool:
    """A delivery that carries the Wiz token header and a Wiz object."""
    getter = headers.get if hasattr(headers, "get") else (lambda _k, _d="": "")
    return bool(getter(TOKEN_HEADER, "")) and isinstance(payload, Mapping) and bool(event_key(payload))


def is_closing(event: str) -> bool:
    """Whether *event* (an event key) resolves, rejects or deletes the object it names."""
    return any(event.endswith(f"_{trigger}") for trigger in CLOSING_TRIGGERS)
