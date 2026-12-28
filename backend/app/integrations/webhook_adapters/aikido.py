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

"""The deliveries of Aikido Security."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.integrations.providers.aikido.webhooks import SIGNATURE_HEADER, trigger_event, verify_signature
from app.integrations.webhook_adapter import EventKeyReader, SignatureScheme, WebhookAdapter, refuse

if TYPE_CHECKING:
    from starlette.datastructures import Headers
    from starlette.requests import Request


def _verify(body: bytes, secret: str, request: Request) -> None:
    """The hex HMAC-SHA256 of the payload, stamped with dispatched_at and refused past its replay window."""
    ok, reason = verify_signature(body, secret, request.headers.get(SIGNATURE_HEADER, ""))
    if not ok:
        refuse(f"Invalid Aikido webhook signature: {reason}")


def _claims(headers: Headers, payload: Any) -> bool:
    return bool(
        headers.get(SIGNATURE_HEADER) and isinstance(payload, dict) and isinstance(payload.get("event_type"), str)
    )


ADAPTER = WebhookAdapter(
    precedence=70,
    signature=SignatureScheme(claims=lambda headers: bool(headers.get(SIGNATURE_HEADER)), verify=_verify),
    # The flat form of ``event_type`` (issue.open.created -> issue_open_created), so a
    # selection never runs on a nested sibling such as issue.open.created.sast.
    event_key=EventKeyReader(claims=_claims, read=lambda _headers, payload: trigger_event(payload["event_type"])),
)
