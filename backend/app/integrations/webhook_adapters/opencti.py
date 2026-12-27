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

"""The deliveries of OpenCTI."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.integrations.webhook_adapter import WebhookAdapter, entity_id


def _pushed_entity(payload: Mapping[str, Any]) -> tuple[str, str] | None:
    """The creation and the updates of an entity share a key; its deletion has its own."""
    facts = payload.get("_opencti_event")
    if not isinstance(facts, Mapping):
        return None
    entity = entity_id(facts.get("stix_id")) or entity_id(facts.get("entity_id"))
    if entity is None:
        return None
    return ("delete" if facts.get("event_type") == "delete" else "state"), entity


ADAPTER = WebhookAdapter(
    # Not read any more; a former sender that still puts it on the wire is told apart by it.
    refusal_headers=("x-opencti-token",),
    pushed_entity=_pushed_entity,
)
