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

"""The agent tools the organization profile's platform services declare (#1676).

The ``organization_context`` built-in group (``builtin_tools/organization_write``)
is a generic layer and names no platform (invariant 18). A platform-specific action on
the profile that an administrator's agent must be able to run is declared by that
platform's own module (its definition and its handler) and listed in :data:`_DECLARING`;
the group registers it as it is.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from app.services.organization import opencrq_agent_tool, opencti_agent_tool
from app.tools.base import ToolDefinition

#: One declared tool: its definition and its async handler.
DeclaredTool = tuple[ToolDefinition, Callable[..., Awaitable[str]]]

#: The modules exposing ``declared_tool(admin, refusal, shared_context_clause)``, in the order of the group.
_DECLARING = (opencrq_agent_tool, opencti_agent_tool)


def declared_organization_tools(
    *, admin: Callable[[Any], Awaitable[Any]], refusal: str, shared_context_clause: str
) -> list[DeclaredTool]:
    """The declared tools, run for the administrator *admin* reads again at the call (else *refusal*)."""
    return [
        module.declared_tool(admin=admin, refusal=refusal, shared_context_clause=shared_context_clause)
        for module in _DECLARING
    ]
