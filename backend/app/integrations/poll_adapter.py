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

"""What the event triggers need of a provider: its polls, its filters and what it provisions.

A provider whose events XTM One polls, filters by its own keys or has delivered
by a trigger it creates on the provider's side declares it in
``integrations/poll_adapters/<provider>.py``. The generic layers
(``services/event_poller.py``, ``services/integration_event_filters.py``,
``services/trigger_provisioning.py``) read it here and name no provider.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.adapter_package import AdapterPackage

if TYPE_CHECKING:
    import httpx
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.assignment import Assignment
    from app.models.integration import Integration


@dataclass(frozen=True)
class PollRequest:
    """One read of an assignment's new events."""

    event: str
    credential: str
    assignment: Assignment
    #: The cursor's writes are held back until the page is dispatched.
    redis: Redis
    #: The tick's shared client, ``None`` to open one.
    http: httpx.AsyncClient | None = None
    integration_id: str | None = None


@dataclass(frozen=True)
class CredentialRequest:
    """Whose credential a poll reads with."""

    provider: str
    integration: Integration
    #: The access token of the person the poll reads as, ``None`` without one. The poller reads it,
    #: after the ownership check: an adapter never reads a stored token itself.
    access_token: Callable[[], str | None]
    db: AsyncSession
    user_id: Any = None


#: Reads one page of new events, oldest first.
Poll = Callable[[PollRequest], Awaitable[list[dict[str, Any]]]]
#: ``(event, payload, filter)`` -> why the filter drops the event, ``None`` when it passes.
EventFilter = Callable[[str, Mapping[str, Any], Mapping[str, Any]], str | None]


@dataclass(frozen=True)
class PollAdapter:
    """The event triggers of one provider."""

    #: Its name in the reason a trigger cannot be served; the provider key when empty.
    label: str = ""
    #: The seconds between two polls of each event.
    intervals: Mapping[str, int] = field(default_factory=dict)
    #: ``(redis, assignment id, seconds)`` -> the seconds to wait, when something else also delivers its events.
    interval: Callable[[Redis, Any, int], Awaitable[int]] | None = None
    #: How each polled event is read.
    polls: Mapping[str, Poll] = field(default_factory=dict)
    #: The credential its polls read with; the holder's access token without one.
    credential: Callable[[CredentialRequest], Awaitable[str | None]] | None = None
    #: ``(client, access token)`` -> the addresses of the mailbox, for a mail provider.
    mailbox_addresses: Callable[[httpx.AsyncClient, str], Awaitable[set[str]]] | None = None
    #: The filter of the events whose keys are not matched against the payload.
    event_filters: Mapping[str, EventFilter] = field(default_factory=dict)
    #: The ones no other provider sends: filtered here whatever provider the payload names.
    exclusive_events: frozenset[str] = frozenset()
    #: The module that creates its triggers on the provider's side: ``maintain(db)``, ``deprovision(db, assignment)``
    #: and, when a trigger carries a ``provision`` block, ``read_provision_spec`` with its ``ProvisionSpecError``.
    provisioner: str = ""


_ADAPTERS = AdapterPackage("app.integrations.poll_adapters", PollAdapter)


def poll_adapter(provider: str | None) -> PollAdapter | None:
    """The adapter of *provider*, ``None`` when its events need none."""
    return _ADAPTERS.get(provider)


def poll_adapters() -> tuple[tuple[str, PollAdapter], ...]:
    """Every provider key with its adapter, sorted by key."""
    return _ADAPTERS.items()


@functools.cache
def _exclusive_filters() -> dict[str, EventFilter]:
    return {
        event: adapter.event_filters[event] for _key, adapter in poll_adapters() for event in adapter.exclusive_events
    }


def exclusive_event_filter(event: str) -> EventFilter | None:
    """The filter of an *event* only one provider sends, ``None`` for any other."""
    return _exclusive_filters().get(event)


def event_filter(event: str, provider: str | None) -> EventFilter | None:
    """The filter of *event* as *provider* sends it, ``None`` when the payload itself is matched."""
    if (own := exclusive_event_filter(event)) is not None:
        return own
    adapter = poll_adapter(provider)
    return adapter.event_filters.get(event) if adapter is not None else None


async def tool_credential(request: CredentialRequest) -> str | None:
    """The credential the provider's tools run on, refreshed when about to expire."""
    from app.services.integration_tools import _get_token

    user_id = str(request.user_id) if request.user_id else None
    token = await _get_token(
        request.db, str(request.integration.id), request.provider, user_id=user_id, integ=request.integration
    )
    return token or None


async def compound_tool_credential(request: CredentialRequest) -> str | None:
    """:func:`tool_credential`, ``None`` unless it carries its site or account (``||``)."""
    token = await tool_credential(request)
    return token if token and "||" in token else None
