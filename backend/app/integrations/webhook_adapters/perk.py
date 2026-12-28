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

"""The deliveries of Perk."""

from __future__ import annotations

import hashlib
import hmac
from typing import TYPE_CHECKING

from app.core.security import timing_safe_str_eq
from app.integrations.webhook_adapter import SignatureScheme, WebhookAdapter, refuse

if TYPE_CHECKING:
    from starlette.requests import Request

_SIGNATURE_HEADER = "Tk-Signature"


def _verify(body: bytes, secret: str, request: Request) -> None:
    """The hex HMAC-SHA256 of the raw body."""
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not timing_safe_str_eq(request.headers.get(_SIGNATURE_HEADER, ""), expected):
        refuse("Invalid Perk webhook signature")


ADAPTER = WebhookAdapter(
    precedence=60,
    signature=SignatureScheme(claims=lambda headers: bool(headers.get(_SIGNATURE_HEADER)), verify=_verify),
    secret_headers=("tk-signature",),
)
