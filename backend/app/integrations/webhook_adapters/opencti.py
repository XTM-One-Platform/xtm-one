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

"""The deliveries of OpenCTI."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.integrations.webhook_adapter import AssignmentDelivery, WebhookAdapter, entity_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.ctem.sources.signal_source_admission import SourceFacts

_FACTS = "_opencti_event"


def _pushed_entity(payload: Mapping[str, Any]) -> tuple[str, str] | None:
    """The creation and the updates of an entity share a key; its deletion has its own."""
    facts = payload.get(_FACTS)
    if not isinstance(facts, Mapping):
        return None
    entity = entity_id(facts.get("stix_id")) or entity_id(facts.get("entity_id"))
    if entity is None:
        return None
    return ("delete" if facts.get("event_type") == "delete" else "state"), entity


def normalize(payload: dict[str, Any]) -> None:
    """Inject ``_opencti_event`` into a notifier delivery (in-place)."""
    data = payload.get("data", {})
    entity_type: Any = ""
    entity_name: Any = ""
    relationship_type: Any = ""
    if isinstance(data, dict):
        entity_type = data.get("type", data.get("entity_type", ""))
        entity_name = data.get("name") or data.get("value") or data.get("observable_value") or data.get("id", "")
        relationship_type = data.get("relationship_type", "")
    payload[_FACTS] = {
        "event_type": payload.get("type", payload.get("action", "unknown")),
        "entity_type": entity_type,
        "entity_name": entity_name,
        "relationship_type": relationship_type,
        "message": payload.get("message", ""),
        **_entity_facts(data),
    }


def _entity_facts(data: object) -> dict[str, Any]:
    """The entity a delivery is about, beyond its id (STIX id, score, labels, link).

    A provisioned notifier posts the whole STIX instance as ``data``
    (``services/opencti_trigger_provisioning.py``): the run gets the entity,
    not an id to look up. Absent fields are left out.
    """
    if not isinstance(data, dict):
        return {}
    ext = data.get("extensions")
    octi: dict[str, Any] = {}
    if isinstance(ext, dict):
        octi = next((v for k, v in ext.items() if isinstance(v, dict) and "opencti" in str(k)), {})
    facts: dict[str, Any] = {}
    stix_id = data.get("id")
    if isinstance(stix_id, str) and stix_id:
        facts["stix_id"] = stix_id
    internal_id = octi.get("id")
    if isinstance(internal_id, str) and internal_id:
        facts["entity_id"] = internal_id
    score = data.get("x_opencti_score", octi.get("score"))
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        facts["score"] = score
    labels = data.get("labels")
    if isinstance(labels, list):
        facts["labels"] = [str(label) for label in labels if isinstance(label, (str, int))][:50]
    for key in ("created", "modified", "description"):
        value = data.get(key)
        if isinstance(value, str) and value:
            facts[key] = value[:2000] if key == "description" else value
    return facts


def _normalized_event_type(payload: object) -> object:
    """The ``_opencti_event.event_type`` of a delivery, ``None`` when it carries none.

    :func:`normalize` writes a mapping, but a sender may post the key itself
    with any JSON value: that names no event. Read on every delivery (the
    ``events`` check always runs), so it must never fail one that runs.
    """
    meta = payload.get(_FACTS) if isinstance(payload, dict) else None
    if not isinstance(meta, dict) or not meta:
        return None
    return meta.get("event_type", "")


def _delivery_id(payload: Mapping[str, Any]) -> str | None:
    """The notifier's ``notification_id``, unique per delivery."""
    notification_id = payload.get("notification_id") or payload.get("notificationId")
    return notification_id if isinstance(notification_id, str) and notification_id else None


async def _trigger_rule(db: Any, trigger_config: object, payload: object, **reader: Any) -> str | None:
    """The CTEM rules: a vulnerability on software we run, and the policy's PIR score thresholds, read live."""
    from app.services.ctem.scoping import trigger_rules as ctem_trigger_rules

    return await ctem_trigger_rules.filter_reason(db, trigger_config, payload, **reader)


def _stamp_tracked_organizations(source: SourceFacts, payload: dict[str, Any]) -> None:
    """The tracked organizations a report or incident names, from the ids the source's
    third-party trigger resolved at provisioning; recorded as path 11 by the inbox drain."""
    from app.services.ctem.signals.signal_inbox import TRACKED_KEY, tracked_named

    named = tracked_named(source.tracking_state(), payload)
    if named:
        payload[TRACKED_KEY] = named


async def _note_analyst_mark(delivery: AssignmentDelivery) -> None:
    """The analyst's mark on a drafted Grouping answers the CTEM review gate waiting on its coverage request."""
    from app.services.ctem.scoping import analyst_mark as ctem_analyst_mark

    await ctem_analyst_mark.note_event("opencti", delivery.payload, verified=delivery.verified)


async def _note_tracked_organizations(delivery: AssignmentDelivery, trigger_config: dict[str, Any]) -> None:
    """The run learns which tracked organizations of its trigger the event concerns; a report or
    incident naming one is a third-party event, recorded once per organization."""
    from app.services.ctem.cases import source_events
    from app.services.organization.events import annotate_payload, named_in_payload

    annotate_payload(delivery.payload, trigger_config)
    await source_events.note_tracked_organizations(
        delivery.payload, named_in_payload(delivery.payload, trigger_config), verified=delivery.verified
    )


async def _held(db: AsyncSession, assignment_id: str, payload: dict[str, Any]) -> str | None:
    """An event concerning tracked organizations that all used their daily run cap runs tomorrow, in one digest."""
    from app.services.organization.run_cap import admit_delivery

    if await admit_delivery(db, assignment_id, payload):
        return None
    return "held for the organization's daily digest"


ADAPTER = WebhookAdapter(
    precedence=10,
    normalize=normalize,
    normalized_event_type=_normalized_event_type,
    delivery_id=_delivery_id,
    pushed_entity=_pushed_entity,
    # Not read any more: a former sender may still put the secret on the wire under it.
    secret_headers=("x-opencti-token",),
    refusal_headers=("x-opencti-token",),
    trigger_rule=_trigger_rule,
    held=_held,
    signals_on_request=True,
    stamp_signal=_stamp_tracked_organizations,
    after_signal=_note_analyst_mark,
    on_assignment=_note_tracked_organizations,
)
