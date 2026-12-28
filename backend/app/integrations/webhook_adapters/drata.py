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

"""The deliveries of a Drata workflow's Send webhook step."""

from __future__ import annotations

import logging
from typing import Any

from app.integrations.webhook_adapter import WebhookAdapter, WebhookDelivery, refuse

logger = logging.getLogger(__name__)

_REFUSAL = "Missing or invalid Drata webhook token"


async def _receive(delivery: WebhookDelivery) -> dict[str, Any]:
    """Refused unless ``Authorization: Bearer <token>`` (the custom header of the workflow step)
    names one of the integration's webhook tokens: no token configured refuses every delivery.
    Then deduplicated on Svix's ``svix-id``."""
    from app.services import drata_webhooks, webhook_deliveries

    headers = delivery.request.headers
    tokens = drata_webhooks.webhook_tokens(delivery.config())
    if not tokens:
        logger.warning("Drata webhook delivery refused (%s): no webhook token configured", delivery.context)
        refuse(_REFUSAL)
    if not drata_webhooks.verify_bearer(headers.get("authorization"), tokens):
        logger.warning("Drata webhook delivery refused (%s): missing or invalid bearer token", delivery.context)
        refuse(_REFUSAL)
    webhook_deliveries.note_proof(webhook_deliveries.TOKEN)
    return await drata_webhooks.dispatch_delivery(
        delivery.integration_id, delivery.payload, headers.get(drata_webhooks.MESSAGE_ID_HEADER)
    )


ADAPTER = WebhookAdapter(receive=_receive)
