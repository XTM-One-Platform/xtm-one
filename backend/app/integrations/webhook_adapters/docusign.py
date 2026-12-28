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

"""The deliveries of DocuSign Connect."""

from __future__ import annotations

import logging
from typing import Any

from app.integrations.webhook_adapter import WebhookAdapter, WebhookDelivery, refuse

logger = logging.getLogger(__name__)

_REFUSAL = "Missing or invalid DocuSign Connect signature"


async def _receive(delivery: WebhookDelivery) -> dict[str, Any]:
    """Refused unless one ``X-DocuSign-Signature-<n>`` signs the raw body under one of the
    integration's Connect HMAC keys: no key configured refuses every delivery. Then
    deduplicated per envelope event in the seen set the poll shares."""
    from app.services import docusign_connect, webhook_deliveries

    config = delivery.config()
    keys = docusign_connect.connect_hmac_keys(config)
    if not keys:
        logger.warning("DocuSign Connect delivery refused (%s): no Connect HMAC key configured", delivery.context)
        refuse(_REFUSAL)
    if not docusign_connect.verify_connect_signature(delivery.body, keys, delivery.request.headers):
        refuse(_REFUSAL)
    webhook_deliveries.note_proof(webhook_deliveries.SIGNATURE)
    return await docusign_connect.dispatch_connect_delivery(delivery.integration_id, config, delivery.payload)


ADAPTER = WebhookAdapter(receive=_receive)
