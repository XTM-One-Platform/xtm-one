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

"""The deliveries of a Jira dynamic webhook."""

from __future__ import annotations

import uuid
from typing import Any

from app.integrations.webhook_adapter import WebhookAdapter, WebhookDelivery, refuse


async def _client_secret(integration_id: str) -> str:
    """The OAuth app's client secret, empty when there is none or it cannot be read."""
    from app.core.database import async_session
    from app.models.integration import Integration
    from app.services.vault import reveal_field

    async with async_session() as db:
        integration = await db.get(Integration, uuid.UUID(integration_id))
        try:
            return (await reveal_field(integration, "client_secret_enc") or "") if integration is not None else ""
        except Exception:
            return ""


async def _receive(delivery: WebhookDelivery) -> dict[str, Any]:
    """Refused unless ``Authorization: Bearer <JWT>`` is signed (HS256) with the integration's
    OAuth client secret: no secret refuses every delivery. Then deduplicated per change in the
    seen set the poll shares."""
    from app.services import jira_webhooks, webhook_deliveries

    secret = await _client_secret(delivery.integration_id)
    if not jira_webhooks.verify_delivery(delivery.request.headers.get("authorization"), secret):
        refuse("Missing or invalid Jira webhook token")
    webhook_deliveries.note_proof(webhook_deliveries.SIGNED_TOKEN)
    return await jira_webhooks.dispatch_delivery(delivery.integration_id, delivery.payload)


ADAPTER = WebhookAdapter(receive=_receive)
