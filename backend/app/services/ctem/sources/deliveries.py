# SPDX-License-Identifier: Apache-2.0

"""What a provider does with its own webhook deliveries, beside the listener table: its contract (#7208).

A provider serves a :class:`SourceDeliveries`, the ``DELIVERIES`` attribute of the module its declaration names
(``deliveries`` of :func:`app.integrations.signal_sources.register_signal_sources`).
``ctem_signal_listeners`` calls it at each step of a verified delivery and names no source to do so.
"""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.ctem_signal_listeners import Listener


@dataclass(frozen=True)
class SourceDeliveries:
    """How the deliveries of one provider are read."""

    #: ``(listener row, payload)`` to the signal fields, ``None`` when the row does not match (pure).
    signal: Callable[[Listener, Mapping[str, Any]], dict[str, Any] | None] | None = None
    #: The event keys that change the state of a finding already recorded: :attr:`act` runs, no signal is recorded.
    acts_on: tuple[str, ...] = ()
    #: ``(event key, payload, integration id, replay)``; never raises.
    act: Callable[[str, Mapping[str, Any], str | None, bool], Awaitable[None]] | None = None
    #: The event keys whose payload is completed before it is matched.
    completes: tuple[str, ...] = ()
    #: ``(payload, integration id)`` to the completed payload; never raises.
    complete: Callable[[Mapping[str, Any], str | None], Awaitable[Mapping[str, Any]]] | None = None
    #: ``(signal fields, payload, integration id)``: names the subject of a matched delivery, in place; never raises.
    name_subject: Callable[[dict[str, Any], Mapping[str, Any], str | None], Awaitable[None]] | None = None


_NONE = SourceDeliveries()


def of(provider: str) -> SourceDeliveries:
    """What *provider* declared for its deliveries; nothing to do when it declared none."""
    from app.services.ctem_signal_sources import DELIVERY_READERS

    module = DELIVERY_READERS.get(provider)
    if not module:
        return _NONE
    declared: SourceDeliveries = importlib.import_module(module).DELIVERIES
    return declared
