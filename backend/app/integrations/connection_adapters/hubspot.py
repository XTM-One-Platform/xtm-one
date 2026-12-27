# SPDX-License-Identifier: Apache-2.0

"""How HubSpot connects."""

from __future__ import annotations

import logging
from typing import Any

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.connection_adapter import ConnectionAdapter
from app.integrations.http import bearer_auth_headers

logger = logging.getLogger(__name__)


# Standard HubSpot CRM object types that emit webhook events. Each ``id`` matches
# the ``subscriptionType`` prefix HubSpot sends (e.g. ``contact.creation`` ->
# ``contact``), which is exactly what the webhook matcher compares against.
STANDARD_OBJECT_TYPES: list[tuple[str, str]] = [
    ("contact", "Contact"),
    ("company", "Company"),
    ("deal", "Deal"),
    ("ticket", "Ticket"),
    ("product", "Product"),
    ("line_item", "Line item"),
    ("quote", "Quote"),
]


async def _list_object_types(token: str) -> list[dict[str, Any]]:
    """The CRM object types, custom ones included when the token reads them."""
    headers = bearer_auth_headers(token)
    # Standard CRM objects are a fixed set; custom objects are fetched
    # best-effort from the CRM schema API (requires the
    # ``crm.schemas.custom.read`` scope — degrade gracefully to the
    # standard list when the call is unavailable or unauthorized).
    elements: list[dict[str, Any]] = [
        {
            "id": obj_id,
            "name": label,
            "group": "Standard objects",
            "metadata": {"object_type": obj_id},
        }
        for obj_id, label in STANDARD_OBJECT_TYPES
    ]
    seen = {obj_id for obj_id, _ in STANDARD_OBJECT_TYPES}
    try:
        async with egress_client(timeout=20) as client:
            resp = await client.get(
                "https://api.hubapi.com/crm/v3/schemas",
                headers=headers,
            )
            if resp.is_success:
                for schema in resp.json().get("results", []):
                    # HubSpot custom-object webhooks use the ``objectTypeId``
                    # (e.g. ``2-12345``) as the ``subscriptionType`` prefix,
                    # so key the element on it to match the webhook payload.
                    type_id = (schema.get("objectTypeId") or "").strip()
                    labels = schema.get("labels") or {}
                    name = labels.get("singular") or schema.get("name") or type_id
                    if type_id and type_id not in seen:
                        seen.add(type_id)
                        elements.append(
                            {
                                "id": type_id,
                                "name": name,
                                "group": "Custom objects",
                                "metadata": {
                                    "object_type": type_id,
                                    "fully_qualified_name": schema.get("fullyQualifiedName", ""),
                                },
                            }
                        )
            else:
                logger.info(
                    "HubSpot crm/v3/schemas returned HTTP %s; returning standard object types only",
                    resp.status_code,
                )
    except Exception as exc:
        logger.warning("Failed to list HubSpot custom object schemas: %s", format_exception_message(exc))
    return elements


def _webhook_secret(extra: dict[str, Any]) -> Any:
    """The app's client secret first."""
    from app.api.v1.webhooks import hubspot_webhook_secret

    return hubspot_webhook_secret(extra)


ADAPTER = ConnectionAdapter(
    webhook_secret=_webhook_secret,
    element_listers={"crm_object_type": _list_object_types},
)
