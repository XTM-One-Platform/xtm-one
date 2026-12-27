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

"""The deliveries of OpenAEV."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.integrations.webhook_adapter import WebhookAdapter, entity_id


def _pushed_entity(payload: Mapping[str, Any]) -> tuple[str, str] | None:
    """The one resource every event of a delivery is about, under its event: each states a different fact."""
    facts = payload.get("_openaev_event")
    if not isinstance(facts, Mapping):
        return None
    groups = payload.get("content")
    found: set[str | None] = set()
    for group in groups if isinstance(groups, list) else []:
        events = group.get("events") if isinstance(group, Mapping) else None
        for event in events if isinstance(events, list) else []:
            found.add(entity_id(event.get("resource_id")) if isinstance(event, Mapping) else None)
    entity = found.pop() if len(found) == 1 else None
    return (str(facts.get("event_type") or ""), entity) if entity is not None else None


ADAPTER = WebhookAdapter(pushed_entity=_pushed_entity)
