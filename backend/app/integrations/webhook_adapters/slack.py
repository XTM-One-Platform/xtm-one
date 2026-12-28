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

"""The deliveries of Slack."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.core.security import verify_slack_signature
from app.integrations.webhook_adapter import EventKeyReader, SignatureScheme, WebhookAdapter, refuse

if TYPE_CHECKING:
    from starlette.requests import Request

_SIGNATURE_HEADER = "X-Slack-Signature"


def _verify(body: bytes, secret: str, request: Request) -> None:
    signature = request.headers.get(_SIGNATURE_HEADER, "")
    if not verify_slack_signature(body, secret, signature, request.headers.get("X-Slack-Request-Timestamp", "")):
        refuse("Invalid Slack signature")


def _delivery_id(payload: Mapping[str, Any]) -> str | None:
    """The Events API's ``event_id``, unique per delivery."""
    event_id = payload.get("event_id")
    return event_id if isinstance(event_id, str) and event_id else None


ADAPTER = WebhookAdapter(
    precedence=30,
    signature=SignatureScheme(
        claims=lambda headers: bool(headers.get(_SIGNATURE_HEADER)), verify=_verify, on_assignment_url=True
    ),
    event_key=EventKeyReader(
        claims=lambda _headers, payload: payload.get("type") == "event_callback",
        read=lambda _headers, payload: payload.get("event", {}).get("type", "message"),
        on_direct_url=False,
    ),
    delivery_id=_delivery_id,
    secret_headers=("x-slack-signature",),
    refusal_headers=("x-slack-signature",),
)
