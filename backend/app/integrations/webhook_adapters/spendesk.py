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

"""The deliveries of Spendesk."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.integrations.providers.spendesk.webhooks import SIGNATURE_HEADER, event_key, verify_signature
from app.integrations.webhook_adapter import EventKeyReader, SignatureScheme, WebhookAdapter, refuse

if TYPE_CHECKING:
    from starlette.requests import Request


def _verify(body: bytes, secret: str, request: Request) -> None:
    """The hex HMAC-SHA256 of the payload."""
    ok, reason = verify_signature(body, secret, request.headers.get(SIGNATURE_HEADER, ""))
    if not ok:
        refuse(f"Invalid Spendesk webhook signature: {reason}")


ADAPTER = WebhookAdapter(
    precedence=120,
    signature=SignatureScheme(claims=lambda headers: bool(headers.get(SIGNATURE_HEADER)), verify=_verify),
    # ``event.entity`` and ``event.eventType`` (payables + created -> payables_created).
    event_key=EventKeyReader(
        claims=lambda headers, payload: bool(headers.get(SIGNATURE_HEADER) and event_key(payload)),
        read=lambda _headers, payload: event_key(payload),
    ),
)
