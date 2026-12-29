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

"""The deliveries of OpenAEV."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

from app.integrations.webhook_adapter import (
    AssignmentDelivery,
    OccurrenceRules,
    TokenHeader,
    WebhookAdapter,
    entity_id,
)

_TOKEN_HEADER = "X-OpenAEV-Token"  # noqa: S105 - a header name, not a secret


def _groups(payload: Mapping[str, Any]) -> Iterator[list[Any]]:
    """The events of each group of a delivery's ``content``."""
    groups = payload.get("content")
    for group in groups if isinstance(groups, list) else []:
        events = group.get("events") if isinstance(group, Mapping) else None
        if isinstance(events, list):
            yield events


def _pushed_entity(payload: Mapping[str, Any]) -> tuple[str, str] | None:
    """The one resource every event of a delivery is about, under its event: each states a different fact."""
    facts = payload.get("_openaev_event")
    if not isinstance(facts, Mapping):
        return None
    found = {
        entity_id(event.get("resource_id")) if isinstance(event, Mapping) else None
        for events in _groups(payload)
        for event in events
    }
    entity = found.pop() if len(found) == 1 else None
    return (str(facts.get("event_type") or ""), entity) if entity is not None else None


def normalize(payload: dict[str, Any]) -> str | None:
    """Inject ``_openaev_event`` into a notification delivery (in-place).

    OpenAEV's default webhook body (no template) is ``notification_name``,
    ``notification_type``, ``platform_url`` and ``content``: groups of events,
    each ``operation``, ``message``, ``resource_type`` and ``resource_id``. A
    provisioned trigger is named ``... - <event>``; that event is returned and
    recorded, ``None`` for a delivery from a trigger XTM One did not provision.
    """
    from app.services.openaev_trigger_provisioning import event_from_notification_name

    event = event_from_notification_name(payload.get("notification_name"))
    first: dict[str, Any] = next((e[0] for e in _groups(payload) if e and isinstance(e[0], dict)), {})
    platform_url = payload.get("platform_url")
    resource_id = first.get("resource_id")
    meta = {
        "event_type": event or str(first.get("operation") or "unknown").lower(),
        "operation": first.get("operation"),
        "resource_type": first.get("resource_type"),
        "resource_id": resource_id,
        "message": first.get("message", ""),
        "trigger_name": payload.get("notification_name"),
    }
    if isinstance(platform_url, str) and platform_url and isinstance(resource_id, str) and resource_id:
        meta["platform_url"] = platform_url.rstrip("/")
    payload["_openaev_event"] = {k: v for k, v in meta.items() if v not in (None, "")}
    return event


async def _claim_occurrence(delivery: AssignmentDelivery) -> tuple[bool, str | None]:
    """A later update of a simulation the assignment already heard finish is a repeat."""
    from app.services.ctem.cases import openaev_events as ctem_openaev_events

    return await ctem_openaev_events.claim_occurrence(
        delivery.event_key,
        delivery.payload,
        integration_id=delivery.integration_id,
        assignment_id=delivery.assignment_id,
        verified=delivery.verified,
    )


async def _release_occurrence(claim: str | None) -> None:
    from app.services.ctem.cases import openaev_events as ctem_openaev_events

    await ctem_openaev_events.release_occurrence(claim)


async def _before_signal(delivery: AssignmentDelivery) -> None:
    """What the scope gate and the inventory resolve the signal on: the targets of a failed
    reachability assertion and of a degraded scenario, the host of a finding, the identity of an asset."""
    from app.services.ctem.cases import openaev_events as ctem_openaev_events

    for stamp in (
        ctem_openaev_events.stamp_reachability_assertion,
        ctem_openaev_events.stamp_scenario_targets,
        ctem_openaev_events.stamp_finding_facts,
        ctem_openaev_events.stamp_asset_facts,
    ):
        await stamp(
            delivery.event_key,
            delivery.payload,
            integration_id=delivery.integration_id,
            verified=delivery.verified,
        )


async def _after_signal(delivery: AssignmentDelivery) -> None:
    """A result a CTEM case waits on moves it."""
    from app.services.ctem.cases import openaev_deliveries

    await openaev_deliveries.note_event(
        delivery.event_key,
        delivery.payload,
        verified=delivery.verified,
        integration_id=delivery.integration_id,
    )


ADAPTER = WebhookAdapter(
    precedence=130,
    # A provisioned notifier sends the integration's webhook_secret as a static
    # header (services/openaev_trigger_provisioning.py).
    token=TokenHeader(name=_TOKEN_HEADER, refusal="Invalid OpenAEV webhook token"),
    normalize=normalize,
    pushed_entity=_pushed_entity,
    signals_on_request=True,
    occurrences=OccurrenceRules(claim=_claim_occurrence, release=_release_occurrence),
    before_signal=_before_signal,
    after_signal=_after_signal,
)
