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

"""The deliveries of WorkRamp, which are not signed: the URL given to WorkRamp carries a token."""

from __future__ import annotations

import logging

from app.core.security import UnusableSecretError, configured_secret
from app.integrations.providers.workramp.webhooks import (
    TOKEN_FIELD,
    TOKEN_PARAM,
    is_delivery,
    token_matches,
    trigger_event,
)
from app.integrations.webhook_adapter import (
    SHARED_TOKEN_HEADER,
    EventKeyReader,
    WebhookAdapter,
    WebhookDelivery,
    refuse,
)

logger = logging.getLogger(__name__)

_REFUSAL = "Missing or invalid WorkRamp webhook token"


def _gate(delivery: WebhookDelivery) -> None:
    """Refuse a delivery that does not carry the integration's webhook token.

    WorkRamp neither signs its webhook deliveries nor sets a custom header, so the
    URL carries the integration's ``webhook_token`` as ``?token=``
    (``X-Webhook-Token`` is accepted too). No token configured refuses every
    delivery: the integration URL is never left open.
    """
    try:
        configured = configured_secret(delivery.config().get(TOKEN_FIELD))
    except UnusableSecretError as exc:
        logger.warning("Webhook delivery refused (%s): %s", delivery.context, exc)
        refuse(_REFUSAL)
    if not configured:
        logger.warning("WorkRamp webhook delivery refused (%s): no webhook token configured", delivery.context)
        refuse(_REFUSAL)
    presented = str(delivery.request.query_params.get(TOKEN_PARAM) or "")
    if not token_matches(presented or delivery.request.headers.get(SHARED_TOKEN_HEADER, ""), configured):
        refuse(_REFUSAL)


ADAPTER = WebhookAdapter(
    precedence=100,
    gate=_gate,
    # workramp_ and the snake form of ``eventType`` (workramp_assignment_completed_guide).
    event_key=EventKeyReader(
        claims=lambda _headers, payload: is_delivery(payload),
        read=lambda _headers, payload: trigger_event(payload["eventType"]),
    ),
)
