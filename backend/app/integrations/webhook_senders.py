# SPDX-License-Identifier: Apache-2.0

"""The webhook senders that prove themselves with their own secret header (#6849).

A sender that signs nothing carries the integration's ``webhook_secret`` in a header of its own. Its provider
package registers it here when it is imported; the webhook routes compare the header, scrub it before a
delivery is stored, and ask the sender for the event key. They name no provider.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class TokenSender:
    """One sender, recognised by the header it alone uses."""

    #: Its name, for the 401 a wrong token gets.
    label: str
    token_header: str
    #: The event of a delivery's JSON body.
    event_key: Callable[[object], str]


_SENDERS: dict[str, TokenSender] = {}


def register_token_sender(provider: str, sender: TokenSender) -> None:
    """Register *provider*'s sender. Idempotent (last wins)."""
    _SENDERS[provider] = sender


def token_sender(headers: Mapping[str, str]) -> TokenSender | None:
    """The sender whose token header *headers* carry, ``None`` when there is none."""
    return next((sender for sender in _SENDERS.values() if headers.get(sender.token_header)), None)


def token_headers() -> frozenset[str]:
    """Every registered token header, lower case: a secret, never stored nor logged."""
    return frozenset(sender.token_header.lower() for sender in _SENDERS.values())
