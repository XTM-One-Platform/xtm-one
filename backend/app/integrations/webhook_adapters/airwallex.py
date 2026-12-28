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

"""The deliveries of Airwallex."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.integrations.providers.airwallex.webhooks import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    is_delivery,
    trigger_event,
    verify_signature,
)
from app.integrations.webhook_adapter import EventKeyReader, SignatureScheme, WebhookAdapter, refuse

if TYPE_CHECKING:
    from starlette.requests import Request


def _verify(body: bytes, secret: str, request: Request) -> None:
    """The hex HMAC-SHA256 of x-timestamp and the raw body."""
    signature, timestamp = request.headers.get(SIGNATURE_HEADER, ""), request.headers.get(TIMESTAMP_HEADER, "")
    ok, reason = verify_signature(body, secret, signature, timestamp)
    if not ok:
        refuse(f"Invalid Airwallex webhook signature: {reason}")


ADAPTER = WebhookAdapter(
    precedence=80,
    # Its signature header is the shared one: the timestamp beside it makes it Airwallex's.
    signature=SignatureScheme(
        claims=lambda headers: bool(headers.get(TIMESTAMP_HEADER) and headers.get(SIGNATURE_HEADER)), verify=_verify
    ),
    # airwallex_ and the flat ``name`` of the Event object.
    event_key=EventKeyReader(
        claims=lambda headers, payload: isinstance(payload, dict) and is_delivery(headers.get, payload),
        read=lambda _headers, payload: trigger_event(payload["name"]),
    ),
)
