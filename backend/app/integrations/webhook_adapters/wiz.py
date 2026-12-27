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

"""The deliveries of Wiz."""

from __future__ import annotations

from app.integrations.providers.wiz_webhooks import TOKEN_HEADER, event_key, is_wiz_delivery
from app.integrations.webhook_adapter import EventKeyReader, TokenHeader, WebhookAdapter

ADAPTER = WebhookAdapter(
    precedence=140,
    # An Automation Rule webhook sends the integration's webhook_secret as a
    # custom header the administrator adds.
    token=TokenHeader(name=TOKEN_HEADER, refusal="Invalid Wiz webhook token"),
    # wiz_<object>_<trigger> (wiz_issue_created, wiz_vulnerability_finding_resolved).
    event_key=EventKeyReader(claims=is_wiz_delivery, read=lambda _headers, payload: event_key(payload)),
)
