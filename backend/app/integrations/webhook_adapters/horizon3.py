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

"""The deliveries of Horizon3 NodeZero."""

from __future__ import annotations

from app.integrations.providers.horizon3.webhooks import TOKEN_HEADER, event_key
from app.integrations.webhook_adapter import EventKeyReader, TokenHeader, WebhookAdapter

ADAPTER = WebhookAdapter(
    precedence=150,
    # A Tripwires Webhook signs nothing: it sends the integration's webhook_secret
    # as a custom header the administrator adds.
    token=TokenHeader(name=TOKEN_HEADER, refusal="Invalid NodeZero webhook token"),
    # The body documents no mark of its own: the header alone says who sent it.
    event_key=EventKeyReader(
        claims=lambda headers, _payload: bool(headers.get(TOKEN_HEADER)),
        read=lambda _headers, payload: event_key(payload),
    ),
)
