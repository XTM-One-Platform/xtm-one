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

"""The deliveries of LinkedIn."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.core.security import verify_linkedin_signature
from app.integrations.webhook_adapter import (
    ClientSecretSignature,
    EventKeyReader,
    SignatureScheme,
    WebhookAdapter,
    refuse,
)

if TYPE_CHECKING:
    from starlette.datastructures import Headers
    from starlette.requests import Request

_SIGNATURE_HEADER = "X-LI-Signature"
_SOCIAL_ACTIONS = "ORGANIZATION_SOCIAL_ACTION_NOTIFICATIONS"


def _matches(body: bytes, secret: str, signature: str) -> bool:
    return verify_linkedin_signature(body, secret, signature)


def _verify(body: bytes, secret: str, request: Request) -> None:
    if not _matches(body, secret, request.headers.get(_SIGNATURE_HEADER, "")):
        refuse("Invalid LinkedIn signature")


def _event_key(_headers: Headers, payload: dict[str, Any]) -> str:
    """``linkedin.<action>`` from the first notification, ``linkedin.social_action`` when it names none."""
    notifications = payload.get("notifications", [])
    action = notifications[0].get("action", "").lower() if notifications else ""
    return f"linkedin.{action}" if action else "linkedin.social_action"


ADAPTER = WebhookAdapter(
    precedence=40,
    signature=SignatureScheme(claims=lambda headers: bool(headers.get(_SIGNATURE_HEADER)), verify=_verify),
    # LinkedIn signs with the OAuth client secret, never with a webhook secret.
    client_secret_signature=ClientSecretSignature(
        header=_SIGNATURE_HEADER, verify=_matches, refusal="Missing or invalid LinkedIn signature"
    ),
    event_key=EventKeyReader(
        claims=lambda _headers, payload: payload.get("type") == _SOCIAL_ACTIONS, read=_event_key, on_direct_url=False
    ),
    secret_headers=("x-li-signature",),
    shared_address=True,
)
