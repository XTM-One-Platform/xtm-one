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

"""How each provider's event deliveries read, whichever way they arrive.

The webhook receivers and the dispatcher serve every provider and name none. A
provider whose deliveries need more than the shared rules says so in
``integrations/webhook_adapters/<provider>.py``; one without a module there
gets the shared rules alone. Light on purpose: an adapter imports no model and
no service at module level, a behaviour imports what it needs when it is called.

Facts another registry already holds stay there: the enriched facts of an event
(``event_enrichment``), a pull request event (``pull_request_events``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from app.core.adapter_package import AdapterPackage

#: Longest entity id a run is keyed by; a longer one keys nothing.
_ENTITY_ID_MAX_CHARS = 200


@dataclass(frozen=True)
class WebhookAdapter:
    """What the generic layers read of one provider's deliveries."""

    #: The authentication headers, lower case, a refused delivery to an
    #: assignment's URL is recorded with (their names, never a value).
    refusal_headers: tuple[str, ...] = ()
    #: ``(event, entity id)`` of the one entity a normalized delivery is about,
    #: ``None`` when it names none or several.
    pushed_entity: Callable[[Mapping[str, Any]], tuple[str, str] | None] | None = None
    #: Event -> the payload field whose value orders its runs: two events of one
    #: value never run side by side.
    ordering_keys: Mapping[str, str] = field(default_factory=dict)
    #: Event -> what it reports, when one agent can receive it several times for
    #: one occurrence (``services/event_run_dedup.py`` holds each kind's key).
    dedup_kinds: Mapping[str, Literal["mail", "calendar"]] = field(default_factory=dict)


_ADAPTERS = AdapterPackage("app.integrations.webhook_adapters", WebhookAdapter)

#: The adapter of a provider that declares none: the shared rules alone.
_SHARED_RULES = WebhookAdapter()


def webhook_adapter(provider: str | None) -> WebhookAdapter:
    """The adapter of *provider*, the shared rules when it declares none."""
    return _ADAPTERS.get(provider) or _SHARED_RULES


def webhook_adapters() -> tuple[tuple[str, WebhookAdapter], ...]:
    """Every provider that declares an adapter, with it, sorted by provider."""
    return _ADAPTERS.items()


def entity_id(value: Any) -> str | None:
    """*value* as an entity id a run may be keyed by, else ``None``."""
    return value if isinstance(value, str) and 0 < len(value) <= _ENTITY_ID_MAX_CHARS else None
