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

"""The deliveries of a Notion webhook subscription."""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from app.integrations.webhook_adapter import WebhookAdapter, WebhookDelivery, refuse

logger = logging.getLogger(__name__)


async def _store_verification_token(delivery: WebhookDelivery, token: str) -> bool:
    """Keep a handshake's token on the integration when none is stored; ``True`` when kept."""
    from app.core.database import async_session
    from app.core.security import encrypt_value
    from app.models.integration import Integration
    from app.services import notion_webhooks

    async with async_session() as db:
        integration = await db.get(Integration, uuid.UUID(delivery.integration_id), with_for_update=True)
        if integration is None or integration.provider != notion_webhooks.PROVIDER:
            return False
        config = delivery.decrypt_webhook_config(integration.extra_config_enc)
        if notion_webhooks.stored_token(config):
            return False
        config[notion_webhooks.TOKEN_FIELD] = token
        integration.extra_config_enc = encrypt_value(json.dumps(config))
        await db.commit()
    return True


async def _receive(delivery: WebhookDelivery) -> dict[str, Any]:
    """A delivery of the subscription.

    The handshake (``{"verification_token": ...}``) is kept when the
    integration holds no token yet, so the admin reads it on the integration
    page and pastes it in Notion's Verify form; a handshake while one is stored
    is refused. An event is refused unless ``X-Notion-Signature`` is the
    HMAC-SHA256 of the raw body with the stored token, then deduplicated per
    event id.
    """
    from app.services import notion_webhooks, webhook_deliveries

    config = delivery.config()
    handshake = notion_webhooks.handshake_token(delivery.payload)
    if handshake is not None:
        if not await _store_verification_token(delivery, handshake):
            logger.warning("Notion handshake refused (%s): a verification token is already stored", delivery.context)
            refuse("A Notion verification token is already stored")
        logger.info("Notion subscription handshake stored (%s)", delivery.context)
        webhook_deliveries.note_url_check()
        return {"status": "ok", "reason": "verification token stored: paste it in Notion's Verify form"}
    signature = delivery.request.headers.get(notion_webhooks.SIGNATURE_HEADER)
    if not notion_webhooks.verify_signature(delivery.body, signature, notion_webhooks.stored_token(config)):
        logger.warning("Notion webhook delivery refused (%s): missing or invalid signature", delivery.context)
        refuse("Missing or invalid Notion signature")
    webhook_deliveries.note_proof(webhook_deliveries.SIGNATURE)
    return await notion_webhooks.dispatch_delivery(delivery.integration_id, delivery.payload)


ADAPTER = WebhookAdapter(receive=_receive)
