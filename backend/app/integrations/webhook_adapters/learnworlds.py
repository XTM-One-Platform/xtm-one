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

"""The deliveries of LearnWorlds."""

from __future__ import annotations

import logging

from app.core.security import UnusableSecretError, configured_secret
from app.integrations.providers.learnworlds.webhooks import (
    SIGNATURE_FIELD,
    SIGNATURE_HEADER,
    is_delivery,
    refused_deliveries,
    signature_matches,
    trigger_event,
)
from app.integrations.webhook_adapter import EventKeyReader, WebhookAdapter, WebhookDelivery, refuse

logger = logging.getLogger(__name__)

_REFUSAL = "Missing or invalid LearnWorlds webhook signature"


def _gate(delivery: WebhookDelivery) -> None:
    """Refuse a delivery that does not carry the school's webhook signature.

    LearnWorlds sends ``Learnworlds-Webhook-Signature: v1=<signature>``, the
    pre-shared value of Settings > Developers > Webhooks, which the admin pastes
    in the integration's ``webhook_signature_secret``. No signature configured
    refuses every delivery: the integration URL is never left open. Every
    refusal is counted (``learnworlds_webhook_refused_total``) by reason.
    """
    config = delivery.config()
    try:
        configured = configured_secret(config.get(SIGNATURE_FIELD))
    except UnusableSecretError as exc:
        refused_deliveries.labels(reason="unusable_secret").inc()
        logger.warning("Webhook delivery refused (%s): %s", delivery.context, exc)
        refuse(_REFUSAL)
    if not configured:
        refused_deliveries.labels(reason="not_configured").inc()
        logger.warning("LearnWorlds webhook delivery refused (%s): no webhook signature configured", delivery.context)
        refuse(_REFUSAL)
    presented = delivery.request.headers.get(SIGNATURE_HEADER, "")
    if not signature_matches(presented, configured):
        refused_deliveries.labels(reason="missing" if not presented else "mismatch").inc()
        logger.warning("LearnWorlds webhook delivery refused (%s): missing or invalid signature", delivery.context)
        refuse(_REFUSAL)


ADAPTER = WebhookAdapter(
    precedence=110,
    gate=_gate,
    assignment_gate=_gate,
    # learnworlds_ and the snake form of ``type`` (learnworlds_enrolled_free_course).
    event_key=EventKeyReader(
        claims=lambda headers, payload: bool(headers.get(SIGNATURE_HEADER)) and is_delivery(payload),
        read=lambda _headers, payload: trigger_event(payload["type"]),
    ),
)
