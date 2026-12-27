# SPDX-License-Identifier: Apache-2.0

"""What the generic layers read of a provider while an integration connects.

The OAuth routes, the element picker, the connection test and the directory
serve every provider and name none. A provider whose sign-in, elements or
credentials follow a rule of their own declares it in
``integrations/connection_adapters/<provider>.py``; one that follows the
standard has no module there and gets the defaults below. Light on purpose: an
adapter imports no provider, model or service at module level, a behaviour
imports what it needs when it is called.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.adapter_package import AdapterPackage

if TYPE_CHECKING:
    from fastapi import Request
    from fastapi.responses import RedirectResponse
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.integrations.directory import DirectoryLookup
    from app.models.integration import Integration


class UnusableCredentialError(Exception):
    """An integration's credential is incomplete; the message says what to do about it."""


@dataclass(frozen=True)
class ConnectionAdapter:
    """How one provider connects, where it departs from the standard."""

    #: The authorize parameter the requested scopes go in.
    scope_param: str = "scope"
    #: The parameters its authorize URL takes besides the standard ones.
    authorize_params: Mapping[str, str] = field(default_factory=dict)
    #: ``(url, extra_config)`` -> an OAuth URL on the host of the configured environment.
    environment_url: Callable[[str | None, dict[str, Any]], str | None] | None = None
    #: The HTTP client options its token requests take, from the integration.
    token_client_options: Callable[[Integration], dict[str, Any]] | None = None
    #: The key its token answer nests the user's own token under.
    signed_in_user_key: str | None = None
    #: ``(token holder, access token)``: what the sign-in learns about the account. Never raises.
    after_authorize: Callable[[Any, str], Awaitable[None]] | None = None
    #: ``(db, integration, access token)``: what a connect asks the provider before anything is stored.
    read_on_connect: Callable[[AsyncSession, Integration, str], Awaitable[Any]] | None = None
    #: ``(integration, answer)``: stores what :attr:`read_on_connect` answered.
    record_on_connect: Callable[[Integration, Any], None] | None = None
    #: ``(code, installation id, db, request)``: a callback that carries no state, sent
    #: when the platform's app is installed from the provider's own pages.
    app_installed: Callable[[str, str, AsyncSession, Request | None], Awaitable[RedirectResponse]] | None = None
    #: ``(token holder reference)``: drops the per-audience tokens redeemed from a replaced grant.
    forget_delegated_tokens: Callable[[str], Awaitable[None]] | None = None
    #: ``(db, integration)``: the client id or secret was edited.
    client_edited: Callable[[AsyncSession, Integration], Awaitable[None]] | None = None
    #: ``(db, integration, rotate the client id)`` -> the client id and secret issued to a partner.
    issue_credential: Callable[[AsyncSession, Integration, bool], Awaitable[tuple[str, str]]] | None = None
    #: Imports the provider's module, which registers its lifecycle hooks and its
    #: connection probe. For a provider with no agent tools: nothing else loads it.
    register: Callable[[], None] | None = None
    #: Its notifications to the platform's shared URL are signed with the client
    #: secret of the OAuth default.
    signs_with_client_secret: bool = False
    #: ``(extra_config)``: reads the secret its webhook deliveries are verified with,
    #: when it is not ``webhook_secret`` alone. Raises on an unusable one.
    webhook_secret: Callable[[dict[str, Any]], Any] | None = None
    #: The person behind an email, when the provider is a company directory.
    directory_lookup: DirectoryLookup | None = None
    #: ``(integration, access token)`` -> the token its element listers take.
    #: Raises :class:`UnusableCredentialError`.
    element_token: Callable[[Any, str], Awaitable[str]] | None = None
    #: Element type (catalog ``element_types``) -> lists the elements a token reaches.
    element_listers: Mapping[str, Callable[[str], Awaitable[list[dict[str, Any]]]]] = field(default_factory=dict)
    #: ``((url, headers), token holder reference, name)``: the connection test of a
    #: sign-in whose permissions one request does not prove.
    delegated_test: Callable[[tuple[str, dict[str, str]], str, str], Awaitable[dict[str, str]]] | None = None


_ADAPTERS = AdapterPackage("app.integrations.connection_adapters", ConnectionAdapter)

_STANDARD = ConnectionAdapter()


def connection_adapter(provider: str | None) -> ConnectionAdapter:
    """How *provider* connects: its own adapter, or the standard."""
    return _ADAPTERS.get(provider) or _STANDARD


def register_providers() -> None:
    """Loads every provider whose hooks and probe nothing else registers."""
    for _, adapter in _ADAPTERS.items():
        if adapter.register is not None:
            adapter.register()


def connection_adapters() -> tuple[tuple[str, ConnectionAdapter], ...]:
    """Every provider that departs from the standard, with its adapter."""
    return _ADAPTERS.items()
