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

"""The deliveries of HubSpot: signed with the app's client secret, in batches."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.core.security import UnusableSecretError, configured_secret, timing_safe_str_eq
from app.integrations.webhook_adapter import BatchEvent, EventBatch, SignatureScheme, WebhookAdapter, refuse

if TYPE_CHECKING:
    from starlette.requests import Request

_SIGNATURE_V3 = "X-HubSpot-Signature-v3"
_SIGNATURE_V2 = "X-HubSpot-Signature-v2"
_SIGNATURE_V1 = "X-HubSpot-Signature"
_MAX_AGE_MS = 300_000

#: The last part of a ``subscriptionType`` -> the event key.
_EVENTS: dict[str, str] = {
    "creation": "entity_created",
    "propertyChange": "entity_updated",
    "deletion": "entity_deleted",
}

#: ``objectTypeId`` of the objects HubSpot reports through the generic
#: ``object.*`` subscriptions (leads, and every standard type a generic
#: subscription can name), as the crm_object_type scope names them.
_OBJECT_TYPE_IDS: dict[str, str] = {
    "0-1": "contact",
    "0-2": "company",
    "0-3": "deal",
    "0-5": "ticket",
    "0-7": "product",
    "0-8": "line_item",
    "0-14": "quote",
    "0-136": "lead",
}


def event_key(subscription_type: str) -> str:
    """``contact.creation`` as ``entity_created``; a subscription of another kind is its own key."""
    parts = subscription_type.rsplit(".", 1)
    return _EVENTS.get(parts[1], subscription_type) if len(parts) == 2 else subscription_type


def object_type(subscription_type: str, object_type_id: object = None) -> str:
    """The object a subscription is about (``contact``).

    A generic subscription (``object.creation``, ``object.propertyChange``...)
    names the object by its ``objectTypeId``: ``0-136`` is ``lead``, a standard
    id its type, and a custom object keeps its ``2-...`` id, as the Scope(s)
    picker keys it.
    """
    parts = subscription_type.rsplit(".", 1)
    if len(parts) != 2:
        return "unknown"
    type_id = str(object_type_id or "").strip()
    if parts[0] == "object" and type_id:
        return _OBJECT_TYPE_IDS.get(type_id, type_id)
    return parts[0]


def _signed_url(request: Request) -> str | None:
    """``str(request.url)`` for a signature, or ``None`` when it cannot be spelled.

    Starlette decodes the query string there as strict UTF-8. uvicorn's parsers
    refuse raw non-ASCII bytes in a URL before the app runs, another ASGI server
    might not - and a URL that cannot be spelled is not one HubSpot signed.
    """
    try:
        return str(request.url)
    except UnicodeDecodeError:
        return None


def webhook_secret(config: Mapping[str, Any]) -> str | None:
    """The secret a delivery is verified with, read out of the integration's config.

    HubSpot signs with the app's ``client_secret``; ``webhook_secret`` is the
    fallback. A configured value no sender can prove gives way to the other
    one. ``None`` when neither is configured; :class:`UnusableSecretError`
    when one is and neither can be used, which refuses every delivery.
    """
    unusable: UnusableSecretError | None = None
    for candidate in (config.get("client_secret"), config.get("webhook_secret")):
        try:
            secret = configured_secret(candidate)
        except UnusableSecretError as exc:
            unusable = unusable or exc
            continue
        if secret:
            return secret
    if unusable is not None:
        raise unusable
    return None


def verify_signature(body: bytes, client_secret: str, request: Request) -> None:
    """Refuse a delivery whose signature does not match (v3 preferred, then v2, then v1).

    Only called once a secret is configured, so the request *must* carry a
    usable signature header: none at all, or a v3 one without its timestamp, is
    refused rather than let through - otherwise an unsigned replay could
    authenticate against a configured secret.
    """
    text = body.decode("utf-8", errors="replace")
    if signature := request.headers.get(_SIGNATURE_V3, ""):
        # HMAC-SHA256 of method, URL, body and timestamp, base64.
        timestamp = request.headers.get("X-HubSpot-Request-Timestamp", "")
        if not timestamp:
            refuse("Missing HubSpot v3 timestamp")
        try:
            expired = abs(time.time() * 1000 - int(timestamp)) > _MAX_AGE_MS
        # OverflowError: a digit string too long for a float (``1`` + 400 zeros)
        # parses as an int and then cannot be subtracted from one.
        except (ValueError, OverflowError):
            refuse("Invalid HubSpot timestamp")
        if expired:
            refuse("HubSpot webhook timestamp expired")
        url = _signed_url(request)
        message = f"{request.method}{url}{text}{timestamp}"
        digest = hmac.new(client_secret.encode(), message.encode(), hashlib.sha256).digest()
        if url is None or not timing_safe_str_eq(signature, base64.b64encode(digest).decode()):
            refuse("Invalid HubSpot v3 signature")
        return
    if signature := request.headers.get(_SIGNATURE_V2, ""):
        # SHA-256 of secret, method, URL and body, hex.
        url = _signed_url(request)
        expected = hashlib.sha256(f"{client_secret}{request.method}{url}{text}".encode()).hexdigest()
        if url is None or not timing_safe_str_eq(signature, expected):
            refuse("Invalid HubSpot v2 signature")
        return
    if signature := request.headers.get(_SIGNATURE_V1, ""):
        # SHA-256 of secret and body, hex.
        if not timing_safe_str_eq(signature, hashlib.sha256((client_secret + text).encode()).hexdigest()):
            refuse("Invalid HubSpot v1 signature")
        return
    refuse("Missing HubSpot signature")


def _batch_event(event: dict[str, Any]) -> BatchEvent:
    subscription = event.get("subscriptionType", "")
    key, kind = event_key(subscription), object_type(subscription, event.get("objectTypeId"))
    object_id = str(event.get("objectId", ""))
    return BatchEvent(
        event_key=key,
        object_type=kind,
        object_id=object_id,
        facts={
            "_hubspot_event": {
                "event_type": key,
                "subscription_type": subscription,
                "object_type": kind,
                "object_type_id": str(event.get("objectTypeId") or ""),
                "object_id": object_id,
                "property_name": event.get("propertyName", ""),
                "property_value": event.get("propertyValue", ""),
                "change_source": event.get("changeSource", ""),
                "portal_id": str(event.get("portalId", "")),
                "occurred_at": event.get("occurredAt"),
            }
        },
    )


def _delivery_id(payload: Mapping[str, Any]) -> str | None:
    """The ``eventId`` of a single event, unique per CRM event."""
    event_id = payload.get("eventId")
    return str(event_id) if isinstance(event_id, (str, int)) and event_id else None


ADAPTER = WebhookAdapter(
    precedence=50,
    signature=SignatureScheme(
        claims=lambda headers: any(headers.get(name) for name in (_SIGNATURE_V3, _SIGNATURE_V2, _SIGNATURE_V1)),
        verify=verify_signature,
        unusable_refusal="Invalid HubSpot signature",
    ),
    webhook_secret=webhook_secret,
    webhook_secret_key="client_secret",  # noqa: S106 - a key name, not a secret
    batch=EventBatch(read=_batch_event, object_scope="crm_object_type"),
    delivery_id=_delivery_id,
    secret_headers=("x-hubspot-signature", "x-hubspot-signature-v2", "x-hubspot-signature-v3"),
)
