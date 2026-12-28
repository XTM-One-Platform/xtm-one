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

"""The deliveries of a Wordsmith webhook endpoint."""

from __future__ import annotations

from typing import Any

from app.integrations.webhook_adapter import WebhookAdapter, WebhookDelivery


async def _receive(delivery: WebhookDelivery) -> dict[str, Any]:
    """Verified with the secret of the endpoint ``Wordsmith-Webhook-Id`` names, then deduplicated
    per event id; a routed question's callback, with the secret kept under its token."""
    from app.services import wordsmith_webhooks

    return await wordsmith_webhooks.dispatch_delivery(
        delivery.integration_id,
        delivery.request.headers,
        delivery.body,
        delivery.payload,
        callback_token=str(delivery.request.query_params.get(wordsmith_webhooks.CALLBACK_PARAM) or ""),
    )


ADAPTER = WebhookAdapter(receive=_receive)
