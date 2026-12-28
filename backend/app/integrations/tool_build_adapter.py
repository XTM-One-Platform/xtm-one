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

"""What a provider's tools take besides its credential when a run builds them.

``services/integration_tools.py`` builds the tools of every bound integration
and names no provider. One whose builder takes more than the token (a scope
held as a boundary, a per-audience token, a callback of the run) declares it in
``integrations/tool_build_adapters/<provider>.py``; the others have no module
there. Light on purpose: an adapter imports no provider, model or service at
module level, a behaviour imports what it needs when it is called.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.core.adapter_package import AdapterPackage

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.channel_bot import ChannelBot
    from app.models.integration import Integration


@dataclass(frozen=True)
class ToolBuild:
    """One integration of a run, as its tools are about to be built."""

    db: AsyncSession
    integration_id: str
    #: The row, ``None`` when the caller holds none.
    integration: Integration | None
    auth_type: str | None
    #: The token holder's reference (a person's own credential, or the integration).
    holder: str
    #: The credential is the acting person's own account.
    own_account: bool
    #: The agent may only read with this binding.
    read_only: bool
    #: The build context of the run.
    context: dict[str, Any]
    #: The run's ENFORCED Scope(s) (``services.element_scope``).
    element_scope: Any
    #: A non-secret field of the integration's configuration, ``""`` when unset.
    extra_value: Callable[[str], Awaitable[str]]


@dataclass(frozen=True)
class ToolBuildAdapter:
    """What one provider's tools take, where it is more than the token."""

    #: The keyword arguments its builder takes, ``None`` when it has no tools to offer yet.
    builder_options: Callable[[ToolBuild], Awaitable[dict[str, Any] | None]] | None = None
    #: The log fields it binds about a resolved integration, none of them secret.
    log_field_names: tuple[str, ...] = ()
    #: The value of each of :attr:`log_field_names`; ``{}`` when it holds none.
    log_fields: Callable[[Integration], dict[str, list[str]]] | None = None
    #: The token its channel bot's builder takes, ``None`` when the bot is incomplete.
    #: Without it, the bot's API key.
    bot_token: Callable[[ChannelBot], Awaitable[str | None]] | None = None
    #: The part of a channel id that names the channel, when its platform writes one
    #: channel in several forms.
    channel_component: Callable[[str], str] | None = None


_ADAPTERS = AdapterPackage("app.integrations.tool_build_adapters", ToolBuildAdapter)

_STANDARD = ToolBuildAdapter()


def tool_build_adapter(provider: str | None) -> ToolBuildAdapter:
    """What *provider*'s tools take: its own adapter, or nothing more than the token."""
    return _ADAPTERS.get(provider) or _STANDARD


def tool_build_log_fields() -> tuple[str, ...]:
    """The log fields every provider's adapter binds."""
    return tuple(name for _, adapter in _ADAPTERS.items() for name in adapter.log_field_names)
