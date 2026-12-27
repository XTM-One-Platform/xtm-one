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

"""What a platform source editor needs to know about OpenCTI and OpenAEV, read as the editor.

The Data sources panel builds an OpenCTI or OpenAEV widget the way each
product's own widget stepper does, and needs the same answers: which entity
types and filter keys exist, which attributes a breakdown may use, which
values a filter may take, and the names of the values a stored widget holds.
Each is one :func:`read_schema` call, ``kind`` naming the question:

========================  =====================================================
``entity_types``          OpenCTI ``subTypes`` (entities: SDO + SCO; relationships:
                          core relationships + sightings); OpenAEV the engine's
                          base entities; OpenCRQ its metric catalog.
``filter_keys``           OpenCTI ``filterKeysSchema`` for the perspective (the
                          keys its widget editor offers); OpenAEV
                          ``/api/engine/schemas`` for the entities.
``attributes``            OpenCTI ``schemaAttributeNames`` for the types, with
                          the common ones; OpenAEV the entities' properties.
``values``                values of one filter key matching ``search``.
``labels``                the display names of stored values (``ids``).
``entities``              entities of ``types`` matching ``search``, or named by
                          their ``ids``: what a dashboard's entity input offers
                          (an OpenCTI custom view's "current entity").
========================  =====================================================

The platform lists entity types, filter keys, attributes and saved filters
whole: a ``search`` narrows them here, on the key and its label.

The same rules as reading a widget: the person's own access to the
integration (``platform_access.resolve_platform_client``, no admin bypass),
the per-person rate and concurrency limits and the bounded transport of
``dashboard_live``; nothing typed is ever spliced into a query (GraphQL
variables, URL parameters); every answer is cut to closed lists of short
strings; a failure is a fixed code. Answers are cached a minute per person.

The questions of one platform are its own module's
(``dashboard_live.<id>_schema.read``); nothing here names one.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from importlib import import_module
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.suite_products import PRODUCT_IDS
from app.services.dashboard_live import LiveError

logger = logging.getLogger(__name__)

KINDS = ("entity_types", "filter_keys", "attributes", "values", "labels", "entities", "saved_filters")
# The kinds a platform answers whole, whatever ``search`` says.
_LISTED_WHOLE = ("entity_types", "filter_keys", "attributes", "saved_filters")


# ── Entry point ──────────────────────────────────────────────────────────────


def _cache_key(user_id: uuid.UUID, integration_id: uuid.UUID, kind: str, params: dict) -> str:
    digest = hashlib.sha256(json.dumps([kind, params], sort_keys=True, default=str).encode()).hexdigest()[:32]
    return f"dashboard-schema:{user_id}:{integration_id}:{digest}"


async def read_schema(
    db: AsyncSession, user_id: uuid.UUID, integration_id: uuid.UUID, source: str, kind: str, params: dict
) -> dict:
    """``{"status": "ok", "items": [...]}`` or ``{"status": "error", "code"}`` (see the module docstring)."""
    from app.core.egress import egress_route
    from app.services.dashboard_live import _cache_get, _cache_set, _enforce_rate, _Slot
    from app.services.platform_access import PlatformAccessError, resolve_platform_client

    try:
        client = await resolve_platform_client(db, user_id, integration_id, source)
    except PlatformAccessError as exc:
        return {"status": "error", "code": exc.code}
    key = _cache_key(user_id, integration_id, kind, params)
    cached = await _cache_get(key)
    if cached is not None:
        return cached
    reader = import_module(f"app.services.dashboard_live.{source}_schema").read
    try:
        await _enforce_rate(user_id)
        async with _Slot(str(user_id)):
            with egress_route(client.route):
                items = await asyncio.wait_for(reader(client, kind, params), timeout=20)
    except LiveError as exc:
        return {"status": "error", "code": exc.code}
    except TimeoutError:
        return {"status": "error", "code": "timeout"}
    except Exception as exc:
        logger.warning("Dashboard schema failed (%s %s %s): %r", source, integration_id, kind, str(exc)[:200])
        return {"status": "error", "code": "upstream_error"}
    if kind in _LISTED_WHOLE and params.get("search"):
        # The platform lists these whole: ``search`` narrows them here, on the key and its label.
        needle = str(params["search"]).lower()
        items = [i for i in items if any(needle in str(i.get(f) or "").lower() for f in ("value", "key", "label"))]
    result: dict[str, Any] = {"status": "ok", "items": items}
    await _cache_set(key, result)
    return result


async def entity_input_names(db: AsyncSession, user_id: uuid.UUID, definition: dict) -> dict[str, str]:
    """The names of the entities the dashboard's entity inputs start on (``dashboard_tokens.starting_tokens``),
    by id, read as *user_id* reads them: what a page without a session (an export's) shows in place of the ids.

    An input its integration or its platform does not name keeps its id: nothing here fails the page.
    """
    from app.services.dashboard_tokens import starting_tokens

    try:
        tokens = starting_tokens(definition)
    except ValueError:
        return {}
    names: dict[str, str] = {}
    for entry in (definition.get("inputs") or {}).values():
        if not isinstance(entry, dict) or entry.get("type") != "input.entity":
            continue
        options = entry.get("options") or {}
        value = tokens.get(str(entry.get("token")))
        ids = [value] if isinstance(value, str) else value if isinstance(value, list) else []
        integration = _uuid(options.get("integration_id"))
        source = options.get("source")
        if not ids or integration is None or source not in PRODUCT_IDS:
            continue
        params = {
            "types": [str(t) for t in options.get("entityTypes") or []][:10] or None,
            "ids": [str(i) for i in ids][:50],
        }
        result = await read_schema(db, user_id, integration, source, "entities", {k: v for k, v in params.items() if v})
        for item in result.get("items") or [] if result.get("status") == "ok" else []:
            if isinstance(item, dict) and item.get("value") in ids and item.get("label"):
                names[str(item["value"])] = str(item["label"])
    return names


def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


__all__ = ["KINDS", "entity_input_names", "read_schema"]
